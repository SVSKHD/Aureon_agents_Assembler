"""Content that exists already: production folders outside Studio (docs/54-studio.md).

POST /brands/{brand}/content/scans      look through the brand's folders again (a job)
GET  /brands/{brand}/content            what the scans found, newest post first
GET  /brands/{brand}/content/{id}       one item with its files and stored numbers
PUT  .../projects/{id}/labels           topic, format and opening of a Studio project
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import func, or_, select

from app.api.v1.studio import HIDDEN, Heavy, ProjectId, StudioRoute
from app.auth.deps import DbSession
from app.models.studio import StudioAsset, StudioContentItem
from app.schemas.studio import (
    StudioContentOut,
    StudioContentPage,
    StudioContentSummary,
    StudioJobOut,
    StudioLabels,
    StudioScanIn,
)
from app.studio import jobs, projects
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
Item = StudioContentItem


async def _summaries(
    db: DbSession, brand: str, rows: list[StudioContentItem]
) -> list[StudioContentSummary]:
    a = StudioAsset
    own = await db.execute(
        select(a.sha256, func.min(a.project_id))
        .where(a.brand_id == brand, a.sha256.in_({i.video_sha256 for i in rows if i.video_sha256}))
        .group_by(a.sha256)
    )
    project: dict[str, str] = {sha: pid for sha, pid in own}
    out = []
    for i in rows:
        source, _, path = i.source_key.partition(":")
        there = {f["role"] for f in i.files if f["available"]}
        out.append(
            StudioContentSummary(
                id=i.id, source=source, path=path, title=i.title, labels=StudioLabels(**i.labels),
                seconds=i.seconds, video_sha256=i.video_sha256, video_available="video" in there,
                cover_available="cover" in there, posts=i.posts, readings=len(i.readings),
                project_id=project.get(i.video_sha256 or ""), missing=i.missing,
                first_seen_at=i.first_seen_at, last_seen_at=i.last_seen_at,
            )
        )  # fmt: skip
    return out


@router.post(
    "/brands/{brand}/content/scans",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def scan_content(
    body: StudioScanIn, ctx: CanEdit, db: DbSession, studio: StudioSettingsDep
) -> Any:
    """Look through the brand's production folders. It only reads; no file is copied or changed."""
    if not studio.STUDIO_CONTENT_ROOTS.get(ctx.brand):
        raise StudioError(409, "no_content_folders", "This brand has no production folders.")
    job, created = await jobs.submit(
        db, brand=ctx.brand, kind="discover", payload={}, idempotency_key=body.idempotency_key,
        created_by=ctx.user_id, max_open=1,
    )  # fmt: skip
    if created:
        ctx.record(db, "content_scan_requested", job=str(job.id))
    await db.commit()
    return job


@router.get("/brands/{brand}/content", response_model=StudioContentPage, openapi_extra=HIDDEN)
async def list_content(
    ctx: CanView,
    db: DbSession,
    studio: StudioSettingsDep,
    q: Annotated[str | None, Query(max_length=120)] = None,
    published: bool | None = None,
    missing: bool | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    """What the scans found, by folder and path, the last one first."""
    query = select(Item).where(Item.brand_id == ctx.brand)
    if q:
        query = query.where(
            or_(Item.title.icontains(q, autoescape=True),
                Item.source_key.icontains(q, autoescape=True))
        )  # fmt: skip
    if published is not None:
        seen = Item.posts.contains([{"status": "published"}])
        query = query.where(seen if published else ~seen)
    if missing is not None:
        query = query.where(Item.missing.is_(missing))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = await db.scalars(query.order_by(Item.source_key.desc()).offset(offset).limit(limit))
    return StudioContentPage(
        sources=sorted(studio.STUDIO_CONTENT_ROOTS.get(ctx.brand, {})), total=total or 0,
        items=await _summaries(db, ctx.brand, list(rows)),
    )  # fmt: skip


@router.get(
    "/brands/{brand}/content/{content_id}", response_model=StudioContentOut, openapi_extra=HIDDEN
)
async def get_content(content_id: uuid.UUID, ctx: CanView, db: DbSession) -> Any:
    """One item with its files and the numbers stored next to them."""
    i = await db.scalar(select(Item).where(Item.brand_id == ctx.brand, Item.id == content_id))
    if i is None:
        raise StudioError(404, "content_not_found", "There is no such content.")
    (summary,) = await _summaries(db, ctx.brand, [i])
    return StudioContentOut(
        item=summary, caption=i.caption, files=i.files, files_left_out=i.files_left_out,
        readings=i.readings,
    )  # fmt: skip


@router.put(
    "/brands/{brand}/projects/{project_id}/labels", response_model=StudioLabels,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def set_labels(
    project_id: ProjectId, body: StudioLabels, ctx: CanEdit, db: DbSession
) -> StudioLabels:
    """Topic, format and opening, for comparing posts. Replaces all three; changes no revision and
    ends no approval."""
    p = await projects.get_project(db, ctx.brand, project_id, lock=True)
    new = body.model_dump(exclude_none=True)
    if p.labels != new:
        p.labels = new
        ctx.record(db, "labels_set", project=project_id, labels=new)
    await db.commit()
    return body
