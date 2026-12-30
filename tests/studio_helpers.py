"""Shared pieces of the Studio tests: a brand folder on the test disk, grants and accounts."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.studio import StudioSocialAccount
from app.studio.errors import StudioError
from app.studio.media import MediaTools
from app.studio.run import Cancelled
from app.studio.settings import StudioSettings
from app.workers.studio import LANES, StudioWorker
from tests.test_finance_db import Env

API = "/api/v1/studio/brands"
STUDIO = StudioSettings(STUDIO_MIN_FREE_GB=0)
BRAND = "motiondozze"
ALL = ["view", "edit", "approve", "publish", "connect"]


def studio_root(settings: Settings) -> Path:
    root = settings.DATA_ROOT / STUDIO.STUDIO_DIR
    root.mkdir(parents=True, exist_ok=True)
    return root


def make_folder(
    settings: Settings, brand: str = BRAND, folder: str = "reel-1", project: str = "reel-1",
    timeline: dict[str, Any] | None = None, **manifest: Any,
) -> Path:  # fmt: skip
    d = studio_root(settings) / "projects" / brand / folder
    d.mkdir(parents=True)
    (d / "reel.mp4").write_bytes(b"video " + project.encode() * 50)
    (d / "cover.jpg").write_bytes(b"cover " + project.encode())
    (d / "cover2.jpg").write_bytes(b"cover two " + project.encode())
    doc: dict[str, Any] = {
        "version": 1,
        "brand_id": brand,
        "project_id": project,
        "title": "Muscle growth",
        "caption": "How muscles grow",
        "assets": [
            {"id": "video", "path": "reel.mp4", "role": "original_video"},
            {"id": "cover", "path": "cover.jpg", "role": "cover"},
            {"id": "cover2", "path": "cover2.jpg", "role": "image"},
        ],
        **manifest,
    }
    if timeline is not None:
        (d / "project.json").write_text(json.dumps(timeline))
        doc["native_project"] = "project.json"
    (d / "manifest.json").write_text(json.dumps(doc))
    return d


def timeline_v4(brand: str = BRAND, project: str = "reel-1", clips: int = 2) -> dict[str, Any]:
    return {
        "schema": 4, "id": project, "brandId": brand, "name": "Reel", "kind": "reel", "revision": 1,
        "fps": 30, "width": 1080, "height": 1920, "aspect": "9:16", "brief": "", "caption": "",
        "scenes": [{"id": "s1", "duration": 60}],
        "tracks": [{"id": "t1", "type": "text"}],
        "clips": [
            {"id": f"c{i}", "sceneId": "s1", "trackId": "t1", "track": "text", "start": 0,
             "duration": 30, "text": f"Line {i}"}
            for i in range(clips)
        ],
        "renderDependencies": [], "licensing": [], "versions": [], "rendered": None,
        "updatedAt": "2026-12-27T00:00:00Z",
    }  # fmt: skip


async def grant(env: Env, who: str, brand: str = BRAND, caps: list[str] | None = None) -> None:
    r = await env.send(
        "admin", "PUT", f"{API}/{brand}/grants/{env.ids[who]}", json={"capabilities": caps or ALL}
    )
    assert r.status_code == 200, r.text


def facts_file(**facts: Any) -> bytes:
    """A stand-in media file: `FakeTools` reads its facts from its content."""
    base = {"kind": "video", "width": 1080, "height": 1920, "codec": "h264", "fps": "30",
            "frames": 900, "constantRate": True, "squarePixels": True, "seconds": 30.0,
            "audio": "aac", "sampleRate": 48000, "channels": 2}  # fmt: skip
    return json.dumps({"facts": {**base, **facts}}).encode()


def _facts(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    return dict(json.loads(raw)["facts"]) if raw.startswith(b'{"facts"') else {}


class FakeTools(MediaTools):
    """FFmpeg's bookkeeping without FFmpeg: outputs are files that state their facts. What the
    real commands produce is tested in tests/test_studio_media.py."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.calls: list[str] = []
        self.before: Callable[[str, asyncio.Event], Awaitable[None]] | None = None

    async def probe(self, path: Path, media_type: str) -> dict[str, Any]:
        if path.read_bytes() == b"broken":  # noqa: ASYNC240
            raise StudioError(422, "unreadable_media", "broken")
        return _facts(path)

    async def run(self, argv: list[str], *, stop: asyncio.Event, **_: Any) -> None:  # type: ignore[override]
        if argv[-1] == "-":  # measuring: tests put FFmpeg's lines into the file's facts
            said = _facts(Path(argv[argv.index("-i") + 1].removeprefix("file:"))).get("says", {})
            if said is None:
                raise StudioError(422, "render_failed", "FFmpeg failed: damaged")
            for name, text in said.items():
                (Path(_["cwd"]) / name).write_text(text)
            return
        inputs = [Path(argv[i + 1].removeprefix("file:")) for i, a in enumerate(argv) if a == "-i"]
        out = Path(argv[-1].removeprefix("file:"))
        what = "join" if "concat" in argv else out.stem.partition("-")[0]
        self.calls.append(what)
        if self.before is not None:
            await self.before(what, stop)
        if stop.is_set():
            raise Cancelled
        if what == "join":
            pieces = [_facts(Path(line[6:-1])) for line in inputs[0].read_text().splitlines()]
            n = sum(p["frames"] for p in pieces)
            new = {**pieces[0], "frames": n, "audio": "aac" if len(inputs) > 1 else None}
        else:
            new = _facts(inputs[0])
            if "-frames:v" in argv:
                new |= {"frames": int(argv[argv.index("-frames:v") + 1]), "audio": None}
        # A nonce, as two real encodings need not be the same bytes.
        out.write_bytes(json.dumps({"facts": new, "n": uuid.uuid4().hex}).encode())  # noqa: ASYNC240


def worker(
    settings: Settings, maker: async_sessionmaker[AsyncSession], tools: FakeTools | None = None,
    studio: StudioSettings = STUDIO,
) -> StudioWorker:  # fmt: skip
    return StudioWorker(settings, studio, maker, tools=tools or FakeTools(settings))


async def drain(w: StudioWorker) -> int:
    """Run every due job, except posts: those need a fake platform."""
    n = 0
    for lane in LANES:
        if lane.name.startswith("publish-"):
            continue
        while await w.run_once(lane):
            n += 1
    return n


async def import_project(
    env: Env, settings: Settings, who: str = "a", brand: str = BRAND, folder: str = "reel-1"
) -> dict[str, Any]:
    r = await env.send(
        who, "POST", f"{API}/{brand}/imports",
        json={"folder": folder, "idempotency_key": f"import-{folder}"},
    )  # fmt: skip
    assert r.status_code == 202, r.text
    await drain(worker(settings, env.maker))
    job = (await env.get(who, f"{API}/{brand}/jobs/{r.json()['id']}")).json()
    assert job["status"] == "succeeded", job
    out: dict[str, Any] = (
        await env.get(who, f"{API}/{brand}/projects/{job['result']['project_id']}")
    ).json()
    return out


async def add_account(
    env: Env, brand: str = BRAND, platform: str = "instagram", external_id: str = "178400001",
    **kw: Any,
) -> uuid.UUID:  # fmt: skip
    async with env.maker() as db, db.begin():
        a = StudioSocialAccount(
            brand_id=brand, platform=platform, external_id=external_id,
            username=kw.pop("username", f"{brand}.official"), **kw,
        )  # fmt: skip
        db.add(a)
        await db.flush()
        return a.id


async def approve(
    env: Env, project: dict[str, Any], account: uuid.UUID, who: str = "a", **dest: Any
) -> Any:
    return await env.send(
        who, "POST", f"{API}/{project['brand_id']}/projects/{project['id']}/approvals",
        json={
            "revision": project["current_revision"],
            "destinations": [{"account_id": str(account), "post_type": "reel", **dest}],
        },
    )  # fmt: skip
