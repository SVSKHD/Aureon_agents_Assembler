"""Shared pieces of the Studio tests: a brand folder on the test disk, grants and accounts."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.studio import StudioSocialAccount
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


def worker(settings: Settings, maker: async_sessionmaker[AsyncSession]) -> StudioWorker:
    return StudioWorker(settings, STUDIO, maker)


async def drain(w: StudioWorker) -> int:
    """Run every due job, except posts: those need a fake platform."""
    n = 0
    for lane in LANES:
        if lane.name == "publish":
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
