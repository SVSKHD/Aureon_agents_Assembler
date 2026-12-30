"""Live events of a brand, the timeline's pictures and loudness, and files that are checked once."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update

from app.core.config import Settings
from app.models.auth import UserSession
from app.models.studio import StudioBrandGrant, StudioJob
from app.studio import events, jobs, overview, projects
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.run import JobRun, Outcome
from app.studio.settings import set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    FakeTools,
    drain,
    facts_file,
    grant,
    import_project,
    make_folder,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
P = f"{API}/{BRAND}/projects/reel-1"


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def _setup(env: Env, settings: Settings) -> None:
    await grant(env, "a")
    folder = make_folder(settings)
    (folder / "reel.mp4").write_bytes(facts_file())
    cover = facts_file(kind="image", width=1080, height=1920, codec="mjpeg", audio=None)
    (folder / "cover.jpg").write_bytes(cover)
    await import_project(env, settings)


async def _upload(env: Env, settings: Settings, tools: FakeTools, name: str, **facts: Any) -> str:
    data = facts_file(**facts)
    body = {"filename": name, "role": "scene", "bytes": len(data)}
    up = (await env.send("a", "POST", f"{P}/uploads", json=body)).json()
    url = f"{P}/uploads/{up['id']}"
    r = await env.send("a", "PUT", f"{url}?offset=0", content=data)
    assert r.status_code == 200, r.text
    r = await env.send("a", "POST", f"{url}/complete")
    assert r.status_code == 202, r.text
    await drain(worker(settings, env.maker, tools))
    return f"up-{up['id']}"


class Watch:
    """The stream of one page, read in the background."""

    def __init__(self, env: Env, redis: Any, session: Any, user: Any, **kw: Any) -> None:
        self.got: list[tuple[str, dict[str, Any], str | None]] = []
        self.pings = 0
        gen = events.events(env.maker, redis, BRAND, session, user, poll_s=0.05, **kw)
        self.task = asyncio.create_task(self._read(gen))

    async def _read(self, gen: Any) -> None:
        async for text in gen:
            if text == events.PING:
                self.pings += 1
            fields = dict(x.split(": ", 1) for x in text.strip().splitlines() if ": " in x)
            if "event" in fields:
                self.got.append((fields["event"], json.loads(fields["data"]), fields.get("id")))

    async def until(self, name: str, **want: Any) -> dict[str, Any]:
        for _ in range(200):
            for event, data, _id in self.got:
                if event == name and want.items() <= data.items():
                    return data
            await asyncio.sleep(0.05)
        raise AssertionError(f"no {name} {want} in {self.got}")


async def _session(env: Env) -> tuple[Any, Any]:
    async with env.maker() as db:
        user = env.ids["a"]
        row = await db.scalar(
            select(UserSession.id)
            .where(UserSession.user_id == user, UserSession.revoked_at.is_(None))
            .order_by(UserSession.created_at.desc())
            .limit(1)
        )
    return row, user


async def test_a_page_hears_of_jobs_their_progress_and_new_revisions(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(events, "TELL_S", 0.02)
    monkeypatch.setattr(events, "PING_S", 0.2)
    async with make_env() as env:
        await _setup(env, settings)
        redis, (session, user) = env.app.state.redis, await _session(env)
        page, go = Watch(env, redis, session, user), asyncio.Event()

        async def handler(run: JobRun) -> Outcome:
            run.progress = 40
            await go.wait()
            return Outcome({"x": 1})

        lane = ws.Lane("t", {"t": handler})
        w = ws.StudioWorker(
            settings, STUDIO, env.maker, (lane,), tools=FakeTools(settings), redis=redis
        )
        async with env.maker() as db, db.begin():
            job, _ = await jobs.submit(
                db, brand=BRAND, kind="t", payload={}, idempotency_key="k", created_by=None
            )
            job_id = str(job.id)
        await page.until("job", id=job_id, status="queued")
        work = asyncio.create_task(w.run_once(lane))
        # Long before the worker writes it to the database.
        await page.until("job", id=job_id, status="running", progress=40)
        assert (await env.get("a", f"{API}/{BRAND}/jobs/{job_id}")).json()["progress"] == 0
        await asyncio.sleep(0.4)
        assert page.pings >= 1
        go.set()
        await work
        done = await page.until("job", id=job_id, status="succeeded", progress=100)
        assert done["result"] == {"x": 1}
        assert page.got[0][1]["resumed"] is False and page.got[0][2], "a place to go on from"

        body = {"base_revision": 1, "caption": "New words"}
        r = await env.send("a", "POST", f"{P}/revisions", json=body)
        assert r.status_code == 201 or r.status_code == 200, r.text
        await page.until("project", id="reel-1", current_revision=2)
        said = [(e, json.dumps(d)) for e, d, _ in page.got]
        assert max(Counter(said).values()) == 1, "nothing is said twice"
        last = page.got[-1][2]
        assert last is not None

        # A page that was away hears what it missed.
        page.task.cancel()
        body = {"base_revision": 2, "caption": "Newer words"}
        await env.send("a", "POST", f"{P}/revisions", json=body)
        back = Watch(env, redis, session, user, last_event_id=last)
        await back.until("project", id="reel-1", current_revision=3)
        assert back.got[0][1]["resumed"] is True
        long_ago = (datetime.fromisoformat(last) - timedelta(hours=1)).isoformat()
        late = Watch(env, redis, session, user, last_event_id=long_ago)
        assert (await late.until("hello"))["resumed"] is False
        late.task.cancel()

        # Without the permission, and without the session, it ends.
        async with env.maker() as db, db.begin():
            await db.execute(update(StudioBrandGrant).values(capabilities=["view"]))
        await asyncio.sleep(0.15)
        assert not back.task.done()
        r = await env.send("admin", "DELETE", f"{API}/{BRAND}/grants/{user}")
        assert r.status_code in (200, 204), r.text
        await back.until("bye", reason="session_ended")
        await asyncio.wait_for(back.task, 2)
        with contextlib.suppress(asyncio.CancelledError):
            await page.task


async def test_no_end_of_a_job_is_missed(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        redis, (session, user) = env.app.state.redis, await _session(env)

        def ended(**times: Any) -> Any:
            return (
                update(StudioJob)
                .where(StudioJob.id == job.id)
                .values(status="failed", error_code="one", lease_owner=None, lease_token=None,
                        locked_until=None, **times)
            )  # fmt: skip

        async with env.maker() as db, db.begin():
            job, _ = await jobs.submit(
                db, brand=BRAND, kind="t", payload={}, idempotency_key="k", created_by=None
            )
        page = Watch(env, redis, session, user)
        await page.until("job", id=str(job.id), status="queued")
        # The transaction that ends it began long ago and was held up by the disk.
        async with env.maker() as db, db.begin():
            await jobs.claim(db, ["t"], owner="w", lease_s=60)
        await page.until("job", id=str(job.id), status="running")
        old = func.now() - timedelta(minutes=5)
        async with env.maker() as db, db.begin():
            await db.execute(ended(finished_at=old, updated_at=old))
        await page.until("job", id=str(job.id), status="failed", error_code="one")

        # Again, and over between two looks.
        n = len(page.got)
        async with env.maker() as db, db.begin():
            found = await db.get(StudioJob, job.id)
            assert found is not None
            await jobs.again(db, found)
            await jobs.claim(db, ["t"], owner="w", lease_s=60)
            await db.execute(ended(finished_at=func.now()))
        for _ in range(100):
            if len(page.got) > n:
                break
            await asyncio.sleep(0.05)
        assert page.got[-1][1]["status"] == "failed" and len(page.got) > n
        page.task.cancel()


async def test_the_stream_is_for_people_with_the_brand_and_ends_by_itself(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(events, "LONGEST_S", 0.0)
    async with make_env() as env:
        await _setup(env, settings)
        r = await env.get("a", f"{API}/{BRAND}/events")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no"
        assert "event: hello" in r.text and "max_duration" in r.text
        assert (await env.get("a", f"{API}/svskhd/events")).status_code == 404

        class Gone:
            async def mget(self, _: Any) -> Any:
                raise ConnectionError

        # Redis only adds the live progress.
        session, user = await _session(env)
        page = Watch(env, Gone(), session, user, longest_s=5)
        async with env.maker() as db, db.begin():
            await jobs.submit(
                db, brand=BRAND, kind="t", payload={}, idempotency_key="k", created_by=None
            )
            await jobs.claim(db, ["t"], owner="w", lease_s=60)
        await page.until("job", kind="t", status="running")
        page.task.cancel()


async def test_a_new_video_gets_its_small_pictures_and_loudness(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(overview, "peaks", lambda _raw, points: b"\x07" * points)
    async with make_env() as env:
        await _setup(env, settings)
        tools = FakeTools(settings)
        asset = await _upload(env, settings, tools, "a.mp4", width=406, height=720,
                              pixelFormat="yuv420p", faststart=True)  # fmt: skip
        assert tools.calls == ["sound", "strip"]
        url = f"{P}/assets/{asset}"
        got = (await env.get("a", f"{url}/overview")).json()
        assert got["ready"] and got["wave"]["points"] == 3000
        assert (got["strip"]["tiles"], got["strip"]["every"], got["strip"]["columns"]) == (
            60,
            0.5,
            10,
        )
        assert (got["strip"]["tile_width"], got["strip"]["tile_height"]) == (54, 96)
        wave = await env.get("a", got["wave"]["url"])
        assert wave.content == b"\x07" * 3000 and "private" in wave.headers["cache-control"]
        strip = await env.get("a", got["strip"]["url"])
        assert strip.headers["content-type"] == "image/jpeg" and strip.content
        same = {"If-None-Match": strip.headers["etag"]}
        assert (await env.get("a", got["strip"]["url"], headers=same)).status_code == 304

        # Made once; when it was removed to save space it is made again.
        ask = {"asset_id": asset}
        for made in (2, 2):
            assert (await env.send("a", "POST", f"{P}/overviews", json=ask)).status_code == 202
            await drain(worker(settings, env.maker, tools))
            assert len(tools.calls) == made
        files = StudioFiles(settings, STUDIO)
        for path in (files.root / "cache").rglob("*.jpg"):
            path.unlink()
        assert (await env.get("a", got["strip"]["url"])).json()["detail"][
            "code"
        ] == "overview_missing"
        assert not (await env.get("a", f"{url}/overview")).json()["ready"]
        await env.send("a", "POST", f"{P}/overviews", json=ask)
        await drain(worker(settings, env.maker, tools))
        assert (await env.get("a", got["strip"]["url"])).status_code == 200

        # A picture has none, and nobody else's brand shows any.
        r = await env.send("a", "POST", f"{P}/overviews", json={"asset_id": "cover"})
        assert r.json()["detail"]["code"] == "no_overview"
        assert not (await env.get("a", f"{P}/assets/cover/overview")).json()["ready"]
        other = got["strip"]["url"].replace(BRAND, "svskhd")
        assert (await env.get("a", other)).status_code == 404


async def test_the_small_copy_comes_first_and_only_what_is_missing_is_made(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(overview, "peaks", lambda raw, points: raw.read_bytes()[:1] * points)
    read_from: list[str] = []
    real = overview.media.strip_args

    def strip_args(src: Path, *a: Any, **kw: Any) -> list[str]:
        read_from.append(src.name)
        return real(src, *a, **kw)

    monkeypatch.setattr(overview.media, "strip_args", strip_args)
    async with make_env() as env:
        await _setup(env, settings)
        for n in range(4):
            tools = FakeTools(settings)
            await _upload(env, settings, tools, f"{n}.mp4", width=2160, height=3840, seconds=20 + n)
            assert tools.calls == ["proxy", "sound", "strip"]
            assert read_from.pop().startswith("proxy-"), "small and quick to read"

        tools = FakeTools(settings)

        async def broken(what: str, _stop: asyncio.Event) -> None:
            if what == "sound":
                raise StudioError(422, "render_failed", "FFmpeg failed: damaged")

        tools.before = broken
        asset = await _upload(env, settings, tools, "b.mp4", width=406, height=720,
                              pixelFormat="yuv420p", faststart=True)  # fmt: skip
        got = (await env.get("a", f"{P}/assets/{asset}/overview")).json()
        assert tools.calls == ["sound", "strip"] and got["strip"]["ready"]
        assert not got["ready"] and not got["wave"]["ready"], "no made-up loudness"
        # Visits do not start it again for a while; then only the missing part is made.
        tools.calls.clear()
        tools.before = None
        ask = {"asset_id": asset}
        r = await env.send("a", "POST", f"{P}/overviews", json=ask)
        assert (r.status_code, r.json()["status"]) == (202, "failed")
        await drain(worker(settings, env.maker, tools))
        assert tools.calls == []
        async with env.maker() as db, db.begin():
            await db.execute(
                update(StudioJob)
                .where(StudioJob.kind == "overview", StudioJob.status == "failed")
                .values(finished_at=func.now() - overview.REST)
            )
        r = await env.send("a", "POST", f"{P}/overviews", json=ask)
        assert r.json()["status"] == "queued"
        await drain(worker(settings, env.maker, tools))
        assert tools.calls == ["sound"]
        assert (await env.get("a", f"{P}/assets/{asset}/overview")).json()["ready"]

        # A codec that ffprobe does not know is no sound to draw.
        tools = FakeTools(settings)
        asset = await _upload(env, settings, tools, "c.mp4", width=406, height=720, audio="None",
                              pixelFormat="yuv420p", faststart=True)  # fmt: skip
        got = (await env.get("a", f"{P}/assets/{asset}/overview")).json()
        assert got["ready"] and got["wave"] is None and tools.calls == ["strip"]


async def test_a_file_is_read_once_per_job_and_a_changed_one_is_noticed(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        reads: list[str] = []
        real = StudioFiles.verify

        def verify(self: StudioFiles, asset: Any) -> Any:
            reads.append(asset.id)
            return real(self, asset)

        monkeypatch.setattr(StudioFiles, "verify", verify)
        async with env.maker() as db, db.begin():
            job, _ = await jobs.submit(
                db, brand=BRAND, kind="t", payload={}, idempotency_key="k", created_by=None
            )
            asset = (await projects.get_assets(db, BRAND, "reel-1", ["video"]))["video"]
            db.expunge_all()
        files = StudioFiles(settings, STUDIO)
        run = JobRun(job, settings, STUDIO, files, env.maker, FakeTools(settings))
        for _ in range(5):
            await run.verify(asset)
        await run.unchanged()
        assert reads == ["video"]
        path = files.root / asset.path
        path.write_bytes(path.read_bytes() + b" ")
        for check in (run.unchanged(), run.verify(asset)):
            with pytest.raises(StudioError) as caught:
                await check
            assert caught.value.code == "asset_changed"
