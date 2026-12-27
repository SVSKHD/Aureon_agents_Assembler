"""A new native project without a folder: an empty one, or the first save of one from a browser."""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioProject, StudioRevision
from app.studio.claude_project import STYLE, TRACKS, now_text
from app.studio.documents import FOLDER, validate_timeline
from app.studio.errors import StudioError
from app.studio.projects import get_revision, new_revision, post_text

SIZES = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}


def blank(
    brand: str, project_id: str, title: str, *, fps: int, aspect: str, brief: str
) -> dict[str, Any]:
    """What the editor starts with: one scene of three seconds and a headline."""
    width, height = SIZES[aspect]
    length = fps * 3
    return {
        "schema": 5, "id": project_id, "brandId": brand, "name": title, "kind": "video",
        "revision": 1, "fps": fps, "width": width, "height": height, "aspect": aspect,
        "brief": brief, "caption": "",
        "scenes": [
            {"id": "scene_1", "name": "Scene 1", "duration": length, "background": "#101013",
             "transition": {"type": "cut", "frames": 0}}
        ],
        "tracks": [
            {"id": t, "type": t, "name": name, "locked": False, "hidden": False, "muted": False,
             "solo": False, "volume": 1}
            for t, name in TRACKS.items()
        ],
        "clips": [
            {"id": "headline", "sceneId": "scene_1", "track": "text", "trackId": "text",
             "name": "Headline", "start": 0, "duration": length, "sourceIn": 0, "sourceFps": 30,
             "extend": "none", "text": title, "style": dict(STYLE), "volume": 1, "speed": 1,
             "transform": {"x": 50, "y": 50, "scale": 1, "rotation": 0, "opacity": 1},
             "fadeIn": 0, "fadeOut": 0, "keyframes": [], "locked": False, "hidden": False}
        ],
        "renderDependencies": ["fonts:Geist"], "licensing": [], "versions": [], "rendered": {},
        "updatedAt": now_text(),
    }  # fmt: skip


async def create(
    db: AsyncSession, brand: str, timeline: dict[str, Any], actor: uuid.UUID
) -> tuple[StudioRevision, bool]:
    """(revision 1, created). The same first save again changes nothing."""
    pid = timeline.get("id")
    if not isinstance(pid, str) or not re.fullmatch(FOLDER, pid):  # uploads get a folder of it
        raise StudioError(
            422, "invalid_project_id", "Use letters, digits, - and _ in a new project's ID."
        )
    validation = validate_timeline(timeline, brand, pid, set())
    if timeline["schema"] != 5:
        raise StudioError(422, "unsupported_schema", "A new project uses timeline schema 5.")
    first = await new_revision(
        db, brand=brand, project_id=pid, number=1, title=timeline["name"],
        caption=post_text(timeline), video_asset_id=None, cover_asset_id=None, timeline=timeline,
        timeline_validation=validation, frame_edit=None, original_visual_hash=None,
        note="Created", actor=actor,
    )  # fmt: skip
    if await db.get(StudioProject, (brand, pid)) is not None:
        there = await get_revision(db, brand, pid, 1)
        if there.content_hash == first.content_hash:
            return there, False
        raise StudioError(409, "project_exists", "Another project has this ID.")
    db.add(StudioProject(brand_id=brand, id=pid, folder=pid, created_by=actor))
    try:
        await db.flush()
    except IntegrityError:
        raise StudioError(409, "project_exists", "Another project has this ID.") from None
    db.add(first)
    await db.flush()
    await db.refresh(first)
    return first, True
