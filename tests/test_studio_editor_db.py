"""Studio editor on PostgreSQL: edits, uploads, renders, delivered parts and proxies through the
API and the worker (docs/54-studio.md). FFmpeg is replaced by `FakeTools`."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.models.studio import StudioAsset, StudioJob
from app.studio import compositor, engine, jobs, uploads
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.run import Outcome
from app.studio.settings import set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    FakeTools,
    add_account,
    approve,
    drain,
    facts_file,
    grant,
    import_project,
    make_folder,
    studio_root,
    timeline_v4,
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


async def _setup(env: Env, settings: Settings, timeline: dict[str, Any] | None = None) -> Path:
    d = make_folder(settings, timeline=timeline)
    (d / "reel.mp4").write_bytes(facts_file())
    (d / "cover.jpg").write_bytes(facts_file(kind="image", width=1080, height=1920, codec="mjpeg"))
    await grant(env, "a")
    await import_project(env, settings)
    return d


async def _ok(env: Env, method: str, path: str, status: int = 200, **kw: Any) -> Any:
    r = await env.send("a", method, path, **kw)
    assert r.status_code == status, r.text
    return r.json() if r.content else None


async def _refused(env: Env, method: str, path: str, code: str, **kw: Any) -> None:
    r = await env.send("a", method, path, **kw)
    assert r.status_code >= 400 and r.json()["detail"]["code"] == code, r.text


async def _plan(env: Env, n: int) -> Any:
    return (await env.get("a", f"{P}/revisions/{n}/render-plan")).json()


async def _job(env: Env, job: dict[str, Any]) -> Any:
    return (await env.get("a", f"{API}/{BRAND}/jobs/{job['id']}")).json()


def _render(n: int, key: str = "render-key-1") -> dict[str, Any]:
    return {"json": {"revision": n, "idempotency_key": key}}


# --- cuts and exports ------------------------------------------------------------------------


async def test_a_cut_is_rendered_once_and_a_second_cut_reuses_its_pieces(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        tools = FakeTools(settings)
        w = worker(settings, env.maker, tools)
        out = await _ok(env, "POST", f"{P}/renders", 200, **_render(1))
        assert out["export"]["id"] == "video" and out["job"] is None  # unchanged: the original

        cut = {"base_revision": 1, "segments": [[0, 450], [600, 900]]}
        edit = await _ok(env, "POST", f"{P}/cuts", json=cut)
        assert edit["revision"]["render_required"] and len(edit["changed_parts"]) == 3
        out = await _ok(env, "POST", f"{P}/renders", 202, **_render(2))
        again = await _ok(env, "POST", f"{P}/renders", 202, **_render(2))
        assert out["job"]["id"] == again["job"]["id"]
        assert await drain(w) == 2  # the render and the check of its file
        job = await _job(env, out["job"])
        assert job["status"] == "succeeded", job
        assert tools.calls == ["piece", "piece", "piece", "join"]
        plan = await _plan(env, 2)
        export = plan["export"]
        assert export["role"] == "export" and export["media"]["frames"] == 750 == plan["frames"]
        assert export["visual_hash"] == plan["visual_hash"]
        assert all(p["ready"] for p in plan["parts"])
        # A caption is not picture or sound: the same export serves the next revision.
        rev = {"base_revision": 2, "caption": "New caption"}
        await _ok(env, "POST", f"{P}/revisions", json=rev)
        out = await _ok(env, "POST", f"{P}/renders", 200, **_render(3, "render-key-2"))
        assert out["export"]["id"] == export["id"]

        cut = {"base_revision": 3, "segments": [[0, 450], [610, 900]]}
        edit = await _ok(env, "POST", f"{P}/cuts", json=cut)
        assert edit["changed_parts"] == ["frames:610-900"]
        tools.calls.clear()
        await _ok(env, "POST", f"{P}/renders", 202, **_render(4, "render-key-3"))
        await drain(w)
        assert tools.calls == ["piece", "join"]

        # The export of this revision can be approved, that of another one cannot.
        account = await add_account(env)
        project = (await env.get("a", P)).json()
        assert (await approve(env, project, account)).json()["detail"]["code"] == "render_required"
        body = {"revision": 4, "video_asset_id": export["id"],
                "destinations": [{"account_id": str(account), "post_type": "reel"}]}  # fmt: skip
        await _refused(env, "POST", f"{P}/approvals", "render_required", json=body)
        body["video_asset_id"] = (await _plan(env, 4))["export"]["id"]
        a = await _ok(env, "POST", f"{P}/approvals", 201, json=body)
        assert a["artifact"]["video"]["assetId"] == body["video_asset_id"]

        # Keeping every frame is the original again.
        whole = {"base_revision": 4, "segments": [[0, 900]]}
        edit = await _ok(env, "POST", f"{P}/cuts", json=whole)
        assert not edit["revision"]["render_required"]
        assert not list((studio_root(settings) / "temp").iterdir())


async def test_a_lost_export_is_rendered_again_under_a_new_id(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        w = worker(settings, env.maker)
        cut = {"base_revision": 1, "segments": [[0, 90]]}
        await _ok(env, "POST", f"{P}/cuts", json=cut)
        await _ok(env, "POST", f"{P}/renders", 202, **_render(2))
        await drain(w)
        first = (await _plan(env, 2))["export"]
        async with env.maker() as db:
            path = await db.scalar(select(StudioAsset.path).where(StudioAsset.id == first["id"]))
        root = studio_root(settings)
        (root / str(path)).unlink()
        for piece in (root / "cache").rglob("*.mp4"):
            piece.unlink()
        assert (await _plan(env, 2))["export"] is None
        await _ok(env, "POST", f"{P}/renders", 202, **_render(2, "render-key-2"))
        await drain(w)
        assert (await _plan(env, 2))["export"]["id"] == first["id"] + "-2"


async def test_a_stopped_render_goes_on_with_its_finished_pieces(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(ws, "BEAT_SECONDS", 0.05)
    async with make_env() as env:
        await _setup(env, settings)
        tools = FakeTools(settings)
        w = worker(settings, env.maker, tools)
        await _ok(env, "POST", f"{P}/cuts", json={"base_revision": 1, "segments": [[0, 890]]})
        job = (await _ok(env, "POST", f"{P}/renders", 202, **_render(2)))["job"]

        async def cancel_second(what: str, stop: asyncio.Event) -> None:
            if len(tools.calls) == 2:
                await _ok(env, "POST", f"{API}/{BRAND}/jobs/{job['id']}/cancel")
                await asyncio.wait_for(stop.wait(), 5)  # the running tool is told at once

        tools.before = cancel_second
        await drain(w)
        assert (await _job(env, job))["status"] == "cancelled"
        assert not list((studio_root(settings) / "temp").iterdir())
        tools.before = None
        tools.calls.clear()
        await _ok(env, "POST", f"{P}/renders", 202, **_render(2, "render-key-2"))
        await drain(w)
        assert tools.calls == ["piece", "piece", "join"]  # of three pieces


async def test_a_changed_source_is_never_rendered(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        d = await _setup(env, settings)
        await _ok(env, "POST", f"{P}/cuts", json={"base_revision": 1, "segments": [[0, 90]]})
        job = (await _ok(env, "POST", f"{P}/renders", 202, **_render(2)))["job"]
        (d / "reel.mp4").write_bytes(facts_file(frames=901))
        await drain(worker(settings, env.maker))
        got = await _job(env, job)
        assert (got["status"], got["error_code"]) == ("failed", "asset_changed")


# --- native timelines ------------------------------------------------------------------------


def _native() -> dict[str, Any]:
    t = timeline_v4()
    t["scenes"].append({"id": "s2", "duration": 30})
    return t


async def test_scenes_are_delivered_once_and_joined(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        d = await _setup(env, settings, _native())
        tools = FakeTools(settings)
        w = worker(settings, env.maker, tools)
        ops = [{"op": "clip.set", "id": "c1", "changes": {"text": "Changed"}}]
        edit = await _ok(env, "POST", f"{P}/edits", json={"base_revision": 1, "edits": ops})
        plan = await _plan(env, 2)
        assert plan["mode"] == "native" and [p["id"] for p in plan["parts"]] == [
            "scene:s1", "scene:s2",
        ]  # fmt: skip
        await _refused(env, "POST", f"{P}/renders", "parts_missing", **_render(2))

        async def add(name: str, **facts: Any) -> None:
            (d / f"{name}.mp4").write_bytes(facts_file(**facts))
            body = {"asset_id": name, "path": f"{name}.mp4", "role": "scene"}
            await _ok(env, "POST", f"{P}/assets", 202, json=body)

        async def deliver(n: int, part: dict[str, Any], asset: str) -> Any:
            body = {"revision": n, "part": part["id"], "key": part["key"], "asset_id": asset}
            job = await _ok(env, "POST", f"{P}/parts", 202, json=body)
            await drain(w)
            return await _job(env, job)

        await add("one", frames=60, seconds=2.0)
        await add("two", frames=30, seconds=1.0)
        await add("short", frames=59, seconds=1.97)
        await drain(w)
        one, two = plan["parts"]
        got = await deliver(2, one, "short")
        assert (got["status"], got["error_code"]) == ("failed", "part_mismatch")
        assert "59 frames, not 60" in got["error"]
        assert (await deliver(2, one, "one"))["status"] == "succeeded"
        assert (await deliver(2, two, "two"))["status"] == "succeeded"
        await _ok(env, "POST", f"{P}/renders", 202, **_render(2))
        await drain(w)
        export = (await _plan(env, 2))["export"]
        assert export["media"]["frames"] == 90 and export["media"]["audio"] is None

        # One scene changes: the other part stays ready, and an old key is refused.
        ops = [{"op": "scene.set", "id": "s2", "changes": {"background": "#fff"}}]
        edit = await _ok(env, "POST", f"{P}/edits", json={"base_revision": 2, "edits": ops})
        assert edit["changed_parts"] == ["scene:s2"]
        plan = await _plan(env, 3)
        assert [p["ready"] for p in plan["parts"]] == [True, False] and plan["export"] is None
        body = {"revision": 3, "part": "scene:s2", "key": two["key"], "asset_id": "two"}
        await _refused(env, "POST", f"{P}/parts", "part_outdated", json=body)

        # A part that the cache dropped can be delivered again.
        for piece in (studio_root(settings) / "cache").rglob("*.mp4"):
            piece.unlink()
        assert (await deliver(3, plan["parts"][0], "one"))["result"]["reused"] is False
        assert (await _plan(env, 3))["parts"][0]["ready"]


async def test_studio_draws_what_it_can_and_asks_for_the_rest(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    drawn: list[int] = []

    def draw(st: Any, t: Any, index: int, out: Path, fps: Any, on_frame: Any) -> None:
        drawn.append(index)
        assert not st.stop()
        on_frame(1)
        out.write_bytes(facts_file(frames=t["scenes"][index]["duration"], audio=None))

    monkeypatch.setattr(compositor, "draw", draw)
    on = STUDIO.model_copy(update={"STUDIO_COMPOSITOR_ENABLED": True})
    shape = {"kind": "rect", "fill": "#ff0000", "strokeWidth": 0, "w": 50, "h": 50}
    t = _native()
    t["tracks"] = [{"id": "t1", "type": "shape"}]
    t["clips"] = [
        {"id": f"c{i}", "sceneId": f"s{i}", "trackId": "t1", "track": "shape", "start": 0,
         "duration": 30, "shape": shape}
        for i in (1, 2)
    ]  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings, t)
        ops = [{"op": "clip.set", "id": "c1", "changes": {"shape": {"fill": "#00ff00"}}}]
        await _ok(env, "POST", f"{P}/edits", json={"base_revision": 1, "edits": ops})
        # Switched off, the plan says what could be drawn, and nothing is.
        part = (await _plan(env, 2))["parts"][0]
        assert part["drawable"] is False and part["unsupported"] == ["compositor_off"]
        await _refused(env, "POST", f"{P}/renders", "parts_missing", **_render(2))
        set_studio_settings(on)
        assert [p["drawable"] for p in (await _plan(env, 2))["parts"]] == [True, True]
        await _ok(env, "POST", f"{P}/renders", 202, **_render(2))
        w = worker(settings, env.maker, studio=on)
        await drain(w)
        plan = await _plan(env, 2)
        assert plan["export"]["media"]["frames"] == 90 and drawn == [0, 1]
        assert [p["ready"] for p in plan["parts"]] == [True, True]
        # One scene changes: only that one is drawn again.
        ops = [{"op": "clip.set", "id": "c2", "changes": {"shape": {"w": 60}}}]
        await _ok(env, "POST", f"{P}/edits", json={"base_revision": 2, "edits": ops})
        await _ok(env, "POST", f"{P}/renders", 202, **_render(3, "render-0003"))
        await drain(w)
        assert drawn == [0, 1, 1] and (await _plan(env, 3))["export"]
        # What it cannot draw is named, and nothing is made without it.
        ops = [{"op": "clip.set", "id": "c2", "changes": {"particles": {"count": 5}}}]
        await _ok(env, "POST", f"{P}/edits", json={"base_revision": 3, "edits": ops})
        two = (await _plan(env, 4))["parts"][1]
        assert (two["ready"], two["drawable"], two["unsupported"]) == (False, False, ["particles"])
        await _refused(env, "POST", f"{P}/renders", "parts_missing", **_render(4, "render-0004"))
        assert len(drawn) == 3


async def test_the_plan_names_the_code_that_drew_or_would_draw(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    def draw(e: Any, st: Any, t: Any, index: int, out: Path, fps: Any, on_frame: Any) -> None:
        out.write_bytes(facts_file(frames=t["scenes"][index]["duration"], audio=None))

    monkeypatch.setattr(engine, "draw", draw)
    off = STUDIO.model_copy(update={"STUDIO_ENGINE_DIR": "/not/here"})
    on = off.model_copy(update={"STUDIO_COMPOSITOR_ENABLED": True})
    shape = {"kind": "rect", "fill": "#ff0000", "strokeWidth": 0, "w": 50, "h": 50}
    t = _native()
    t["tracks"] = [{"id": "t1", "type": "shape"}]
    t["clips"] = [{"id": "c1", "sceneId": "s1", "trackId": "t1", "track": "shape", "start": 0,
                   "duration": 30, "shape": shape}]  # fmt: skip
    root = studio_root(settings)
    async with make_env() as env:
        await _setup(env, settings, t)
        ops = [{"op": "clip.set", "id": "c1", "changes": {"shape": {"fill": "#00ff00"}}}]
        await _ok(env, "POST", f"{P}/edits", json={"base_revision": 1, "edits": ops})
        set_studio_settings(on)
        assert (await _plan(env, 2))["compositor"] is None  # no worker with an engine yet
        engine.announce(root, engine.Engine("v:1", {}, editor="first"))
        assert (await _plan(env, 2))["compositor"] == "first"
        set_studio_settings(off)
        assert (await _plan(env, 2))["compositor"] is None
        set_studio_settings(on)
        await _ok(env, "POST", f"{P}/renders", 202, **_render(2))
        await drain(worker(settings, env.maker, studio=on))
        engine.announce(root, engine.Engine("v:2", {}, editor="second"))
        plan = await _plan(env, 2)
        assert plan["export"] and plan["compositor"] == "first"  # the finished file is the old one
        ops = [{"op": "clip.set", "id": "c1", "changes": {"shape": {"w": 60}}}]
        await _ok(env, "POST", f"{P}/edits", json={"base_revision": 2, "edits": ops})
        assert (await _plan(env, 3))["compositor"] == "second"


async def test_edits_are_all_or_nothing_and_readable_in_parts(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings, _native())
        good = {"op": "clip.set", "id": "c1", "changes": {"text": "x"}}
        bad = {"op": "clip.set", "id": "c1", "changes": {"trackId": "nope"}}
        await _refused(
            env, "POST", f"{P}/edits", "invalid_timeline",
            json={"base_revision": 1, "edits": [good, bad]},
        )  # fmt: skip
        assert (await env.get("a", P)).json()["current_revision"] == 1
        same = {"op": "clip.set", "id": "c1", "changes": {"text": "Line 1"}}
        out = await _ok(env, "POST", f"{P}/edits", json={"base_revision": 1, "edits": [same]})
        assert not out["created"] and out["revision"]["number"] == 1
        await _ok(env, "POST", f"{P}/edits", json={"base_revision": 1, "edits": [good]})
        await _refused(
            env, "POST", f"{P}/edits", "revision_conflict",
            json={"base_revision": 1, "edits": [good]},
        )  # fmt: skip
        outline = (await env.get("a", f"{P}/revisions/2/outline")).json()
        assert outline["frames"] == 90 and [s["clips"] for s in outline["scenes"]] == [2, 0]
        clips = (await env.get("a", f"{P}/revisions/2/clips?scene_id=s1&limit=1&offset=1")).json()
        assert clips["total"] == 2 and clips["items"][0]["text"] == "x"
        await _refused(
            env, "POST", f"{P}/cuts", "native_project",
            json={"base_revision": 2, "segments": [[0, 5]]},
        )  # fmt: skip


# --- proxies and files -----------------------------------------------------------------------


async def test_a_proxy_is_made_once(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        tools = FakeTools(settings)
        w = worker(settings, env.maker, tools)
        for _ in range(2):
            job = await _ok(env, "POST", f"{P}/proxies", 202, json={"asset_id": "video"})
            await drain(w)
        assert (await _job(env, job))["result"]["reused"] and tools.calls == ["proxy"]
        proxy = next(a for a in (await env.get("a", P)).json()["assets"] if a["proxy_of"])
        assert proxy["proxy_of"] == "video" and proxy["media"]["frames"] == 900
        await _refused(env, "POST", f"{P}/proxies", "not_a_video", json={"asset_id": "cover"})


async def test_an_upload_is_resumable_private_and_checked(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        await grant(env, "b")
        data = facts_file(kind="image", width=1080, height=1350, codec="mjpeg")
        body = {"filename": "new cover.jpg", "role": "cover", "bytes": len(data)}
        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        url = f"{P}/uploads/{up['id']}"
        await _ok(env, "PUT", f"{url}?offset=0", content=data[:50])
        await _refused(env, "PUT", f"{url}?offset=0", "upload_offset", content=data[:50])
        await _refused(env, "POST", f"{url}/complete", "upload_offset")
        r = await env.send("b", "PUT", f"{url}?offset=50", content=data[50:])
        assert r.status_code == 404  # another person of the same brand
        assert (await env.get("a", url)).json()["offset"] == 50
        await _ok(env, "PUT", f"{url}?offset=50", content=data[50:])
        job = await _ok(env, "POST", f"{url}/complete", 202)
        await drain(worker(settings, env.maker))
        got = await _job(env, job)
        assert got["result"] == {"asset_id": f"up-{up['id']}"}, got
        rev = {"base_revision": 1, "cover_asset_id": f"up-{up['id']}"}
        assert (await _ok(env, "POST", f"{P}/revisions", json=rev))["number"] == 2
        # The answer to "complete" may get lost: asking again finds the same job.
        assert (await _ok(env, "POST", f"{url}/complete", 202))["id"] == job["id"]
        assert (await env.get("a", url)).json()["offset"] == len(data)
        await _refused(env, "PUT", f"{url}?offset=0", "upload_complete", content=data[:50])
        await _refused(env, "DELETE", url, "upload_complete")

        body |= {"bytes": 6, "sha256": "0" * 64}
        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        await _ok(env, "PUT", f"{P}/uploads/{up['id']}?offset=0", content=b"broken")
        job = await _ok(env, "POST", f"{P}/uploads/{up['id']}/complete", 202)
        await drain(worker(settings, env.maker))
        assert (await _job(env, job))["error_code"] == "checksum_mismatch"
        generated = studio_root(settings) / "generated"
        assert len([p for p in generated.rglob("*") if p.is_file()]) == 1

        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        await _ok(env, "DELETE", f"{P}/uploads/{up['id']}", 204)
        assert not list((studio_root(settings) / "temp").iterdir())


async def test_pieces_arrive_in_any_order_and_at_the_same_time(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(uploads, "WRITE_BYTES", 7)
    init = StudioFiles.__init__

    def small(self: StudioFiles, *a: Any) -> None:
        init(self, *a)
        self.piece_bytes = 50

    monkeypatch.setattr(StudioFiles, "__init__", small)
    set_studio_settings(STUDIO.model_copy(update={"STUDIO_AUTO_PROXY": False}))
    async with make_env() as env:
        await _setup(env, settings)
        data = facts_file(kind="image", width=1080, height=1350, codec="png")
        data += b" " * (223 - len(data))
        body = {"filename": "a.png", "role": "image", "bytes": len(data), "pieces": True}
        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        url, at = f"{P}/uploads/{up['id']}", list(range(0, len(data), up["max_piece_bytes"]))
        assert up["pieces"] and up["parallel"] > 1 and up["missing"] == at and len(at) > 2
        size = up["max_piece_bytes"]

        async def put(o: int) -> Any:
            return await _ok(env, "PUT", f"{url}?offset={o}", content=data[o : o + size])

        await asyncio.gather(put(at[-1]), put(at[1]))
        await put(at[1])  # again after a lost answer
        now = (await env.get("a", url)).json()
        assert now["offset"] == 0 and now["missing"] == [at[0], *at[2:-1]]
        assert now["received"] == size + len(data) - at[-1]
        await _refused(env, "POST", f"{url}/complete", "upload_offset")
        await _refused(env, "PUT", f"{url}?offset=3", "invalid_piece", content=b"1")
        # A connection that broke in the middle of a piece leaves it missing.
        await _refused(env, "PUT", f"{url}?offset=0", "invalid_piece", content=data[: size - 1])
        await _refused(env, "PUT", f"{url}?offset=0", "invalid_piece", content=data[: size + 1])
        await asyncio.gather(*(put(o) for o in now["missing"]))
        sha = hashlib.sha256(data).hexdigest()
        await _refused(env, "POST", f"{url}/complete", "checksum_required")
        jobs_ = [
            await _ok(env, "POST", f"{url}/complete", 202, json={"sha256": sha}) for _ in range(2)
        ]
        assert jobs_[0]["id"] == jobs_[1]["id"]
        w = worker(settings, env.maker)
        await drain(w)
        assert (await _job(env, jobs_[0]))["result"] == {"asset_id": f"up-{up['id']}"}
        # The check runs once more (a worker presumed dead): the registered file stays.
        await _run_again(env, jobs_[0]["id"])
        await drain(w)
        assert (await _job(env, jobs_[0]))["result"] == {"asset_id": f"up-{up['id']}"}
        generated = studio_root(settings) / "generated"
        assert len([p for p in generated.rglob("*") if p.is_file()]) == 1

        # The same file again is the asset that is there already, and takes no second place.
        again = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        url = f"{P}/uploads/{again['id']}"
        await asyncio.gather(*(put(o) for o in at))
        job = await _ok(env, "POST", f"{url}/complete", 202, json={"sha256": sha})
        for _ in range(2):  # and once more after the answer of the first run was lost
            await drain(w)
            got = (await _job(env, job))["result"]
            assert got == {"asset_id": f"up-{up['id']}", "reused": True}
            assert len([p for p in generated.rglob("*") if p.is_file()]) == 1
            await _run_again(env, job["id"])


async def _run_again(env: Env, job_id: str) -> None:
    async with env.maker() as db, db.begin():
        await jobs.again(db, await jobs.get(db, BRAND, uuid.UUID(job_id)))


async def test_a_stopped_check_can_run_again_and_open_uploads_are_limited(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        data = facts_file(kind="image", width=1080, height=1350, codec="png")
        sha = {"sha256": hashlib.sha256(data).hexdigest()}
        body = {"filename": "a.png", "role": "image", "bytes": len(data), "pieces": True}
        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        url = f"{P}/uploads/{up['id']}"
        await _ok(env, "PUT", f"{url}?offset=0", content=data)
        job = await _ok(env, "POST", f"{url}/complete", 202, json=sha)
        async with env.maker() as db, db.begin():
            await jobs.cancel(db, BRAND, uuid.UUID(job["id"]))
        again = await _ok(env, "POST", f"{url}/complete", 202, json=sha)
        assert again["id"] == job["id"] and again["status"] == "queued"
        await drain(worker(settings, env.maker))
        assert (await _job(env, job))["result"] == {"asset_id": f"up-{up['id']}"}

        monkeypatch.setattr(uploads, "MAX_OPEN", 1)
        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)  # the finished one is not open
        await _refused(env, "POST", f"{P}/uploads", "too_many_uploads", json=body)
        await _ok(env, "DELETE", f"{P}/uploads/{up['id']}", 204)
        up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
        assert len(list((studio_root(settings) / "temp").glob("upload-*"))) == 1

        async def silent() -> Any:
            yield data[:3]
            await asyncio.sleep(5)

        monkeypatch.setattr(uploads, "SILENCE_S", 0.05)
        with pytest.raises(StudioError, match="stopped arriving"):
            async for _ in uploads._heard(silent()):
                pass


async def test_a_new_video_gets_an_editing_copy_only_when_it_needs_one(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        tools = FakeTools(settings)
        w = worker(settings, env.maker, tools)
        for name, more, made in (
            ("small.mp4", {"width": 406, "height": 720}, 0),
            ("phone.mp4", {"width": 406, "height": 720, "constantRate": False}, 1),
            ("large.mp4", {}, 2),
        ):
            data = facts_file(pixelFormat="yuv420p", faststart=True, codec="h264", **more)
            body = {"filename": name, "role": "scene", "bytes": len(data)}
            up = await _ok(env, "POST", f"{P}/uploads", 201, json=body)
            await _ok(env, "PUT", f"{P}/uploads/{up['id']}?offset=0", content=data)
            await _ok(env, "POST", f"{P}/uploads/{up['id']}/complete", 202)
            await drain(w)
            assert tools.calls.count("proxy") == made, name


def test_nothing_slow_stands_in_front_of_a_new_file_or_its_copy() -> None:
    lanes = {kind: lane.name for lane in ws.LANES for kind in lane.handlers}
    assert lanes["asset"] not in {lanes[k] for k in ("discover", "import", "render", "proxy")}
    assert lanes["proxy"] not in {lanes[k] for k in ("render", "part", "qa", "discover")}


async def test_a_new_job_is_picked_up_at_once(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(ws, "POLL_SECONDS", 60.0)
    async with make_env() as env:
        done = asyncio.Event()

        async def handler(run: Any) -> Outcome:
            done.set()
            return Outcome({})

        lane = ws.Lane("t", {"t": handler})
        w = ws.StudioWorker(settings, STUDIO, env.maker, (lane,), tools=FakeTools(settings))
        engine = env.maker.kw["bind"]
        tasks = [asyncio.create_task(w.serve_lane(lane)), asyncio.create_task(w.listen(engine))]
        try:
            await asyncio.sleep(1)
            async with env.maker() as db, db.begin():
                await jobs.submit(
                    db, brand=BRAND, kind="t", payload={}, idempotency_key="k", created_by=None
                )
            await asyncio.wait_for(done.wait(), 5)
        finally:
            w.stop()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)


async def test_work_nobody_announced_is_found_by_one_look_for_all_lanes(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    """A retry whose time has come and a job whose worker is gone: nobody sends a message."""
    monkeypatch.setattr(ws, "POLL_SECONDS", 0.2)
    monkeypatch.setattr(ws, "LOOK_SECONDS", 60.0)
    async with make_env() as env:
        ran: list[str] = []

        async def handler(run: Any) -> Outcome:
            ran.append(run.job.kind)
            return Outcome({})

        async def submit(kind: str) -> None:
            await jobs.submit(
                db, brand=BRAND, kind=kind, payload={}, idempotency_key=kind, created_by=None
            )

        async with env.maker() as db, db.begin():
            for kind in ("later", "left", "future"):
                await submit(kind)
        await env.sql("UPDATE studio.jobs SET run_after = now() + interval '1 hour'")
        async with env.maker() as db:
            assert await jobs.due(db) == []
        lanes = tuple(ws.Lane(k, {k: handler}) for k in ("later", "left", "future"))
        w = ws.StudioWorker(settings, STUDIO, env.maker, lanes, tools=FakeTools(settings))
        tasks = [asyncio.create_task(w.serve_lane(lane)) for lane in lanes]
        tasks.append(asyncio.create_task(w.watch_due()))
        try:
            await asyncio.sleep(1)
            assert ran == []
            await env.sql("UPDATE studio.jobs SET run_after = now() WHERE kind = 'later'")
            await env.sql(
                "UPDATE studio.jobs SET status = 'running', run_after = now(), attempts = 1, "
                "lease_token = gen_random_uuid(), lease_owner = 'gone', "
                "locked_until = now() - interval '1 minute' WHERE kind = 'left'"
            )
            for _ in range(50):
                if len(ran) == 2:
                    break
                await asyncio.sleep(0.1)
            assert sorted(ran) == ["later", "left"]
        finally:
            w.stop()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)


async def test_unreadable_originals_are_not_imported(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        d = make_folder(settings)
        (d / "reel.mp4").write_bytes(b"broken")
        await grant(env, "a")
        body = {"folder": "reel-1", "idempotency_key": "import-reel-1"}
        job = await _ok(env, "POST", f"{API}/{BRAND}/imports", 202, json=body)
        await drain(worker(settings, env.maker))
        assert (await _job(env, job))["error_code"] == "unreadable_media"
        # Only the cut lane's own facts allow frame edits.
        (d / "reel.mp4").write_bytes(facts_file(constantRate=False))
        body["idempotency_key"] = "import-reel-2"
        await _ok(env, "POST", f"{API}/{BRAND}/imports", 202, json=body)
        await drain(worker(settings, env.maker))
        cut = {"base_revision": 1, "segments": [[0, 5]]}
        await _refused(env, "POST", f"{P}/cuts", "variable_frame_rate", json=cut)


async def test_one_encoder_serves_the_brands_in_turn(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        for brand in (BRAND, "svskhd"):
            d = make_folder(settings, brand=brand)
            (d / "reel.mp4").write_bytes(facts_file())
            await grant(env, "a", brand)
            await import_project(env, settings, brand=brand)
        for brand, frames in ((BRAND, 5), (BRAND, 6), ("svskhd", 5)):
            p = f"{API}/{brand}/projects/reel-1"
            base = (await env.get("a", p)).json()["current_revision"]
            cut = {"base_revision": base, "segments": [[0, frames]]}
            await _ok(env, "POST", f"{p}/cuts", json=cut)
            await _ok(env, "POST", f"{p}/renders", 202, **_render(base + 1, f"render-{frames}"))
        media = next(lane for lane in ws.LANES if lane.name == "media")
        w = worker(settings, env.maker)
        while await w.run_once(media):
            pass
        async with env.maker() as db:
            rows = await db.scalars(
                select(StudioJob).where(StudioJob.kind == "render").order_by(StudioJob.started_at)
            )
            order = [(j.brand_id, j.status) for j in rows]
        assert order == [(BRAND, "succeeded"), ("svskhd", "succeeded"), (BRAND, "succeeded")]
        assert media.total == 1
