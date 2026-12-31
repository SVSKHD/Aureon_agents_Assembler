"""Content that exists already: production folders outside Studio (docs/54-studio.md).

POST /brands/{brand}/content/scans      look through the brand's folders again (a job)
GET  /brands/{brand}/content            what the scans found, newest post first
GET  /brands/{brand}/content/{id}       one item with its files and stored numbers
GET  /brands/{brand}/content/{id}/file  one of its files: the video, the cover, a text
GET  /brands/{brand}/production         schedules and render queue outside Studio
GET  /brands/{brand}/lifecycle          where every video stands, on every platform
GET  /brands/{brand}/results            numbers of posts and accounts that are run outside
POST /brands/{brand}/results/refresh    ask for a new reading of them
PUT  .../projects/{id}/labels           topic, format and opening of a Studio project
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Header, Query, Response
from sqlalchemy import and_, func, or_, select

from app.api.v1.studio import HIDDEN, FilesDep, Heavy, ProjectId, StudioRoute
from app.auth.deps import DbSession
from app.models.studio import StudioAsset, StudioContentItem, StudioContentSource
from app.schemas.studio import (
    LifecycleStage,
    ProductionStage,
    StudioAskedOut,
    StudioContentOut,
    StudioContentPage,
    StudioContentSourceOut,
    StudioContentSummary,
    StudioJobOut,
    StudioLabels,
    StudioLifecycleItem,
    StudioLifecycleOut,
    StudioPostResult,
    StudioProductionOut,
    StudioResultsOut,
    StudioScanIn,
)
from app.studio import calendar, jobs, lifecycle, numbers, projects, watch
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError
from app.studio.files import media_type_for, open_below, stream
from app.studio.settings import StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
Item = StudioContentItem


async def _summaries(
    db: DbSession, brand: str, rows: list[StudioContentItem]
) -> list[StudioContentSummary]:
    a = StudioAsset
    own = await db.execute(
        select(a.sha256, a.project_id, a.id,
               and_(a.purged_at.is_(None), a.quarantined_at.is_(None)))
        .where(a.brand_id == brand, a.sha256.in_({i.video_sha256 for i in rows if i.video_sha256}))
    )  # fmt: skip
    project: dict[str, tuple[str, str | None]] = {}
    exact: dict[tuple[str, str], str | None] = {}
    # The first one by name, but one that still has the video before one that does not.
    for sha, pid, aid, usable in sorted(own.tuples(), key=lambda r: (r[0], not r[3], r[1], r[2])):
        project.setdefault(sha, (pid, aid if usable else None))
        exact.setdefault((sha, pid), aid if usable else None)
    out = []
    for i in rows:
        source, _, path = i.source_key.partition(":")
        there = {f["role"] for f in i.files if f["available"]}
        own_id: str | None
        own_id, asset = project.get(i.video_sha256 or "", (None, None))
        if i.project_id is not None:  # the project that follows it goes first
            own_id, asset = i.project_id, exact.get((i.video_sha256 or "", i.project_id))
        out.append(
            StudioContentSummary(
                id=i.id, source=source, path=path, title=i.title, labels=StudioLabels(**i.labels),
                seconds=i.seconds, video_sha256=i.video_sha256, video_available="video" in there,
                cover_available="cover" in there, posts=i.posts, readings=len(i.readings),
                project_id=own_id, project_asset_id=asset,
                project_waiting=bool(i.synced.get("waiting")),
                video_path=calendar.file_path(i, "video"),
                cover_path=calendar.file_path(i, "cover") or calendar.file_path(i, "image"),
                stage=i.stage, scheduled_at=i.scheduled_at, schedule=i.schedule,
                series=i.details.get("series"), missing=i.missing,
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
    planned: Annotated[bool | None, Query(description="Has a posting time")] = None,
    stage: ProductionStage | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    """What the scans found, by folder and path, the last one first; with `planned=true` by
    posting time, the first one first."""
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
    if planned is not None:
        timed = Item.scheduled_at.is_not(None)
        query = query.where(timed if planned else ~timed)
    if stage is not None:
        query = query.where(Item.stage == stage)
    order = (Item.scheduled_at, Item.source_key) if planned else (Item.source_key.desc(),)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = await db.scalars(query.order_by(*order).offset(offset).limit(limit))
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
        readings=i.readings, details=i.details,
    )  # fmt: skip


@router.get("/brands/{brand}/lifecycle", response_model=StudioLifecycleOut, openapi_extra=HIDDEN)
async def get_lifecycle(
    ctx: CanView,
    db: DbSession,
    files: FilesDep,
    studio: StudioSettingsDep,
    stage: Annotated[
        list[LifecycleStage] | None, Query(max_length=13, description="Only these; all if left out")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> Any:
    """Where every video of the brand stands: made, waiting for a decision, released, posted. One
    list for what Studio posts and what a program outside posts, with each platform's own state."""
    found = await lifecycle.entries(
        db, files, ctx.brand, studio.STUDIO_CONTENT_ROOTS.get(ctx.brand, {}),
        archived="archived" in (stage or ()),
    )  # fmt: skip
    counts: dict[str, int] = {}
    for e in found:
        counts[e.stage] = counts.get(e.stage, 0) + 1
    picked = [e for e in found if stage is None or e.stage in stage]
    # What comes next goes first; what is done, the last one first.
    done = {"published", "partly_published", "failed", "unconfirmed", "archived"}
    ahead = sorted((e for e in picked if e.stage not in done), key=lifecycle.order)
    past = sorted((e for e in picked if e.stage in done), key=lifecycle.order, reverse=True)
    past.sort(key=lambda e: e.at is None)
    items = [*ahead, *past][:limit]
    return StudioLifecycleOut.model_validate(
        {"counts": counts, "total": len(picked),
         "items": [StudioLifecycleItem.model_validate(e) for e in items]}
    )  # fmt: skip


# What a person may look at. Archives, sources and data files stay on the server.
SHOWN = ("video", "other_video", "cover", "image", "audio", "narration", "script", "caption",
         "document")  # fmt: skip


@router.get(
    "/brands/{brand}/content/{content_id}/file",
    response_class=Response,
    responses={206: {"description": "Part of the file"}, 416: {"description": "Bad range"}},
    openapi_extra=HIDDEN,
)
async def content_file(
    content_id: uuid.UUID,
    path: Annotated[str, Query(min_length=1, max_length=700)],
    ctx: CanView,
    db: DbSession,
    studio: StudioSettingsDep,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    if_range: Annotated[str | None, Header()] = None,
) -> Response:
    """A file that a scan noted, by its `path`, with byte ranges for seeking. Nothing is copied."""
    i = await db.scalar(select(Item).where(Item.brand_id == ctx.brand, Item.id == content_id))
    if i is None:
        raise StudioError(404, "content_not_found", "There is no such content.")
    noted = next((f for f in i.files if f["path"] == path and f["role"] in SHOWN), None)
    if noted is None:
        raise StudioError(404, "file_not_found", "This content has no such file.")
    root = studio.STUDIO_CONTENT_ROOTS.get(ctx.brand, {}).get(i.source_key.partition(":")[0])
    await db.commit()  # the connection goes back before the download starts
    if root is None:
        raise StudioError(409, "no_content_folders", "This production folder is not set up.")

    def serve() -> Response:
        if not Path(root).is_dir():
            raise StudioError(503, "content_unavailable", "The production folder is not there.")
        try:
            fd = open_below(Path(root), path)
        except OSError:
            raise StudioError(404, "file_not_found", "This file is not there any more.") from None
        st = os.fstat(fd)
        if (st.st_size, st.st_mtime_ns) != (noted["bytes"], noted["mtime_ns"]):
            os.close(fd)
            raise StudioError(409, "asset_changed", "The file changed; the next scan notes it.")
        text = PurePosixPath(path).suffix.lower() in (".txt", ".md", ".srt", ".json")
        kind = "text/plain; charset=utf-8" if text else media_type_for(path)
        tag = noted["sha256"] or f"{st.st_size}-{st.st_mtime_ns}"
        name = re.sub(r"[^A-Za-z0-9._-]", "_", PurePosixPath(path).name)[-100:]
        return stream(fd, st.st_size, f'"{tag}"', name, kind, range_header, if_range)

    return await anyio.to_thread.run_sync(serve)


@router.get("/brands/{brand}/production", response_model=StudioProductionOut, openapi_extra=HIDDEN)
async def production(ctx: CanView, db: DbSession, studio: StudioSettingsDep) -> Any:
    """Schedules and render queue outside Studio, as their own programs wrote them down. Studio
    neither starts, moves nor posts any of it."""
    s, wanted = StudioContentSource, studio.STUDIO_CONTENT_ROOTS.get(ctx.brand, {})
    rows = {r.name: r for r in await db.scalars(select(s).where(s.brand_id == ctx.brand))}
    counts = await db.execute(
        select(Item.stage, func.count())
        .where(Item.brand_id == ctx.brand, Item.stage.is_not(None), Item.missing.is_(False))
        .group_by(Item.stage)
    )
    queue = rows.get(watch.QUEUE) if studio.STUDIO_RENDER_QUEUE_DIR else None
    return StudioProductionOut(
        sources=[
            StudioContentSourceOut(name=n, seen_at=r.seen_at, available=r.available,
                                   status=r.status)
            for n in sorted(wanted) if (r := rows.get(n))
        ],
        queue=queue.status if queue and queue.available else None,
        queue_seen_at=queue.seen_at if queue else None,
        every_seconds=studio.STUDIO_CONTENT_WATCH_SECONDS if wanted else 0,
        stages=dict(counts.tuples().all()),
    )  # fmt: skip


# The platforms' own numbers move slowly; asking more often only uses up their limits.
ASK_GAP = timedelta(minutes=5)


@router.get("/brands/{brand}/results", response_model=StudioResultsOut, openapi_extra=HIDDEN)
async def get_results(ctx: CanView, db: DbSession, studio: StudioSettingsDep) -> Any:
    """Numbers of posts and accounts that a program outside Studio is in charge of, each with the
    time it was read. What a platform did not say is left out or null, never 0."""
    row = await db.get(StudioContentSource, (ctx.brand, watch.NUMBERS))
    said = row.status if row else {}
    items = await db.scalars(
        select(Item).where(Item.brand_id == ctx.brand, func.jsonb_array_length(Item.posts) > 0)
    )
    posts = []
    for i in items:
        for p in i.posts:
            if p["status"] != "published" or not p["published_at"]:
                continue
            posts.append(
                StudioPostResult(
                    content_id=i.id, project_id=i.project_id, title=i.title,
                    platform=p["platform"], url=p["url"], published_at=p["published_at"],
                    **numbers.result(i.readings, p["platform"]),
                )
            )  # fmt: skip
    where = studio.STUDIO_NUMBERS_DIR

    def wish() -> tuple[datetime | None, bool]:
        folder = Path(where)
        return numbers.asked(folder, ctx.brand), numbers.can_ask(folder)

    asked, can = await anyio.to_thread.run_sync(wish) if where and row else (None, False)
    return StudioResultsOut.model_validate(
        {"taken_at": said.get("taken"), "next_at": said.get("next"), "asked_at": asked,
         "can_ask": can, "errors": said.get("errors", []),
         "accounts": said.get("accounts", []),
         "posts": sorted(posts, key=lambda p: (p.published_at, p.platform), reverse=True)}
    )  # fmt: skip


@router.post(
    "/brands/{brand}/results/refresh", response_model=StudioAskedOut, status_code=202,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def refresh_results(ctx: CanEdit, db: DbSession, studio: StudioSettingsDep) -> StudioAskedOut:
    """Asks the program outside for a new reading. It reads only, and nothing is posted."""
    row = await db.get(StudioContentSource, (ctx.brand, watch.NUMBERS))
    if not studio.STUDIO_NUMBERS_DIR or row is None:
        raise StudioError(409, "no_outside_numbers", "No program outside reads numbers for this "
                          "brand.")  # fmt: skip
    folder, now = Path(studio.STUDIO_NUMBERS_DIR), datetime.now(UTC)
    if had := await anyio.to_thread.run_sync(numbers.asked, folder, ctx.brand):
        return StudioAskedOut(asked_at=had)
    # A run that read one post is no reason to refuse; one that read everything is.
    # The file may be newer than what the worker has taken over.
    told = await anyio.to_thread.run_sync(numbers.read, folder, ctx.brand)
    full = max(row.status.get("full") or "", (told[0]["full"] if told else None) or "")
    if full and now - datetime.fromisoformat(full) < ASK_GAP:
        raise StudioError(409, "just_read", "The numbers were read less than five minutes ago.")
    try:
        await anyio.to_thread.run_sync(numbers.ask, folder, ctx.brand)
    except OSError:
        raise StudioError(503, "content_unavailable", "The folder for the numbers cannot be "
                          "written.") from None  # fmt: skip
    ctx.record(db, "numbers_asked")
    await db.commit()
    return StudioAskedOut(asked_at=now)


@router.put(
    "/brands/{brand}/projects/{project_id}/labels", response_model=StudioLabels,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def set_labels(
    project_id: ProjectId, body: StudioLabels, ctx: CanEdit, db: DbSession
) -> StudioLabels:
    """Topic, format and opening, for comparing posts. Replaces all three; changes no revision and
    ends no approval."""
    p = await projects.get_project(db, ctx.brand, project_id, lock=True, active=True)
    new = body.model_dump(exclude_none=True)
    if p.labels != new:
        p.labels = new
        ctx.record(db, "labels_set", project=project_id, labels=new)
    await db.commit()
    return body
