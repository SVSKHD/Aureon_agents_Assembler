"""Studio checks of a finished video (docs/54-studio.md).

GET   .../projects/{id}/revisions/{n}/qa    the report: file, captions, safe area, logo, rights
POST  .../projects/{id}/qa                  measure a video (exports are measured by themselves)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.api.v1.studio import HIDDEN, FilesDep, Heavy, ProjectId, StudioRoute
from app.api.v1.studio_editor import PROJECT, RevisionNo, queue_work
from app.auth.deps import DbSession
from app.schemas.studio import StudioJobOut, StudioQaCheck, StudioQaIn, StudioQaOut
from app.studio import projects, qa, renders
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)


@router.get(PROJECT + "/revisions/{number}/qa", response_model=StudioQaOut, openapi_extra=HIDDEN)
async def get_qa(
    project_id: ProjectId, number: RevisionNo, ctx: CanView, db: DbSession, files: FilesDep
) -> Any:
    """What the programs found. A person still has to watch the video."""
    rev = await projects.get_revision(db, ctx.brand, project_id, number)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    if rev.render_required:
        video = await renders.export_of(db, files, ctx.brand, project_id, rev.visual_hash)
    else:
        video = assets.get(rev.video_asset_id or "")
    status, checks = qa.report(rev, assets, video)
    note = (video.meta or {}).get("qa") if video else None
    return StudioQaOut(
        revision=number, asset_id=video.id if video else None,
        measured_at=note["at"] if note else None, status=status,
        checks=[StudioQaCheck(**c) for c in checks], for_a_person=list(qa.FOR_A_PERSON),
    )  # fmt: skip


@router.post(
    PROJECT + "/qa",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def start_qa(project_id: ProjectId, body: StudioQaIn, ctx: CanEdit, db: DbSession) -> Any:
    """Decode a video once and store what is measured with it. Uses no AI."""
    a = (await projects.get_assets(db, ctx.brand, project_id, [body.asset_id]))[body.asset_id]
    if not a.media_type.startswith("video/"):
        raise StudioError(422, "not_a_video", "Only videos are checked.")
    return await queue_work(db, ctx, project_id, "qa", body.model_dump(), repeat=True)
