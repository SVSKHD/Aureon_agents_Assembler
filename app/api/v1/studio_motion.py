"""Motion graphics made of HTML (docs/60-studio-motion.md).

GET/POST .../projects/{id}/motions               the project's graphics; draw one (a job)
GET      .../projects/{id}/motions/{asset_id}    the page and the values a file was made of
"""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter

from app.api.v1.studio import HIDDEN, AssetIdPath, FilesDep, Heavy, ProjectId, StudioRoute
from app.api.v1.studio_editor import MAX_OPEN_LONG, PROJECT, queue_work
from app.auth.deps import DbSession
from app.models.studio import StudioAsset
from app.schemas.studio import StudioJobOut
from app.schemas.studio_motion import StudioMotionIn, StudioMotionOut, StudioMotionsOut
from app.studio import context, media, motion, projects
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
SECONDS = 5.0


def _item(a: StudioAsset) -> dict[str, Any]:
    m = a.meta["motion"]
    rate = media.frame_rate(m["fps"])
    assert rate is not None
    return {
        "asset_id": a.id, "name": m["name"], "seconds": float(m["frames"] / rate),
        "width": m["width"], "height": m["height"], "available": a.available,
        "created_at": a.created_at, "html": m["html"], "values": m["values"],
    }  # fmt: skip


@router.get(PROJECT + "/motions", response_model=StudioMotionsOut, openapi_extra=HIDDEN)
async def list_motions(
    project_id: ProjectId, ctx: CanView, db: DbSession, files: FilesDep, studio: StudioSettingsDep
) -> Any:
    """The project's motion graphics, newest first, and whether more can be drawn now."""
    await projects.get_project(db, ctx.brand, project_id)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    items = [_item(a) for a in assets.values() if "motion" in (a.meta or {})]
    by = await anyio.to_thread.run_sync(motion.maker, files, studio)
    return {
        "enabled": by is not None,
        "items": sorted(items, key=lambda x: x["created_at"], reverse=True),
    }


@router.get(PROJECT + "/motions/{asset_id}", response_model=StudioMotionOut, openapi_extra=HIDDEN)
async def get_motion(
    project_id: ProjectId, asset_id: AssetIdPath, ctx: CanView, db: DbSession
) -> Any:
    """The page and the values a graphic was made of, so that it can be changed."""
    a = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    if "motion" not in (a.meta or {}):
        raise StudioError(404, "motion_not_found", "This file is no motion graphic.")
    return _item(a)


@router.post(
    PROJECT + "/motions",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def make_motion(
    project_id: ProjectId, body: StudioMotionIn, ctx: CanEdit, db: DbSession, files: FilesDep,
    studio: StudioSettingsDep,
) -> Any:  # fmt: skip
    """Draw a page of HTML as a video of the project. Uses no AI. The result names the new file;
    asking again for the same page with the same values gives the same file."""
    if await anyio.to_thread.run_sync(motion.maker, files, studio) is None:
        raise StudioError(409, "motion_disabled", "Graphics are not drawn on this server now.")
    said = motion.check(body.html)
    context._small(body.values, motion.MAX_VALUES, "The values")
    p = await projects.get_project(db, ctx.brand, project_id, active=True)
    t = (await projects.get_revision(db, ctx.brand, project_id, p.current_revision)).timeline or {}
    fps = str(t.get("fps") or 30)
    rate = media.frame_rate(fps)
    assert rate is not None
    width = int(body.width or said["width"] or t.get("width") or 1080)
    height = int(body.height or said["height"] or t.get("height") or 1920)
    if width % 2 or height % 2 or min(width, height) < 240 or max(width, height) > 3840:
        raise StudioError(422, "invalid_motion", "Width and height: even, from 240 to 3840.")
    seconds = body.seconds or said["duration"] or SECONDS
    if not 0.2 <= seconds <= motion.MAX_SECONDS:
        raise StudioError(422, "invalid_motion", f"At most {motion.MAX_SECONDS} seconds.")
    frames = max(1, round(seconds * rate))
    if frames * width * height > motion.MAX_PIXELS:
        raise StudioError(422, "invalid_motion", "Too much to draw: make it shorter or smaller.")
    payload = {
        "name": body.name, "html": body.html, "values": body.values, "fps": fps,
        "frames": frames, "width": width, "height": height,
    }  # fmt: skip
    return await queue_work(
        db, ctx, project_id, "motion", payload, repeat=True, max_open=MAX_OPEN_LONG
    )
