"""Aureon Music machine API (docs/46-music.md): the licensed library and CPU FFmpeg renders.

    GET    /api/v1/music/health                     music:read
    GET    /api/v1/music/tracks                     music:read      (filters, page_size <= 100)
    GET    /api/v1/music/tracks/{id}                music:read      (waveform + usage)
    GET    /api/v1/music/tracks/{id}/preview        music:preview   (MP3, HTTP Range)
    POST   /api/v1/music/tracks/upload              music:upload    (multipart file + metadata)
    POST   /api/v1/music/tracks/import              music:upload    (inbox: admin; url: hosts)
    PATCH  /api/v1/music/tracks/{id}                music:write
    DELETE /api/v1/music/tracks/{id}?purge=         music:delete    (purge: admin)
    POST   /api/v1/music/tracks/{id}/usage          music:render    (a manual pick)
    GET    /api/v1/music/categories                 music:read
    POST   /api/v1/music/recommend                  music:recommend
    POST   /api/v1/music/render                     music:render    (202 new, 200 replay)
    GET    /api/v1/music/jobs/{id}                  music:render
    DELETE /api/v1/music/jobs/{id}                  music:render    (cancel, or remove output)
    GET    /api/v1/music/stats                      music:read      (global for music:admin)
    GET    /api/v1/music/renders/{id}/file?exp&sig  public: HMAC-signed, short-lived

Authentication is app/music/auth.py (`music_key`): API keys or Aureon tokens, never the session
cookie, so these routes need no CSRF. SAFETY_RULES in app/api/ui.py keep them out of the UI.

Safety rules: responses never carry storage paths, key hashes, lease fields or FFmpeg stderr;
a client sees shared tracks plus its own private tracks, and only its own jobs (others: 404);
every write is audited (music_*); MusicError maps to {"detail": {"code", "message"}} here only.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError
from sqlalchemy import func, select, text

from app.agents.trading.ratelimit import BrokerRateLimiter, RateLimitExceeded, Window
from app.api.ui import ui_module
from app.auth.deps import DbSession, SettingsDep
from app.core.logging import get_logger
from app.models.agents import Agent
from app.models.music import MusicRenderJob
from app.music import cleanup, jobs, recommend, storage, streaming
from app.music.auth import audit, require
from app.music.contracts import MusicError, Viewer
from app.music.library import LibraryService, track_out
from app.music.scopes import CATEGORIES
from app.schemas.music import (
    CategoryList,
    CategoryOut,
    HealthOut,
    JobAccepted,
    JobOut,
    RecommendationOut,
    RecommendIn,
    RecommendOut,
    RenderIn,
    Segment,
    StatsOut,
    TrackFilters,
    TrackImportIn,
    TrackIngestOut,
    TrackMetadataIn,
    TrackOut,
    TrackPage,
    TrackUpdateIn,
    UsageIn,
)
from app.services.audit import ClientInfo

log = get_logger(__name__)
# Machine route: SAFETY_RULES in app/api/ui.py keeps it hidden from the UI manifest.
UI_MODULE = ui_module("music", label="Music", group="media", icon="music", order=47)
router = APIRouter(prefix="/v1/music", tags=["music"])

WORKER_AGENT_ID = "music"

Read = Annotated[Viewer, Depends(require("music:read"))]
Preview = Annotated[Viewer, Depends(require("music:preview"))]
Upload = Annotated[Viewer, Depends(require("music:upload"))]
Write = Annotated[Viewer, Depends(require("music:write"))]
Delete = Annotated[Viewer, Depends(require("music:delete"))]
Recommend = Annotated[Viewer, Depends(require("music:recommend"))]
Render = Annotated[Viewer, Depends(require("music:render"))]


@contextmanager
def music_errors() -> Iterator[None]:
    """The one place a MusicError becomes an HTTP answer."""
    try:
        yield
    except MusicError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": exc.message}) from exc


def _not_found(what: str = "track") -> HTTPException:
    return HTTPException(404, detail={"code": "not_found", "message": f"no such {what}"})


async def _wake(request: Request, settings: Any) -> None:
    try:
        await jobs.wake(request.app.state.redis, settings)
    except Exception as exc:  # the worker also polls every MUSIC_POLL_SECONDS
        log.warning("music_wake_failed", error=type(exc).__name__)


# --- health and categories -------------------------------------------------------------------


@router.get("/health", response_model=HealthOut)
async def health(viewer: Read, settings: SettingsDep, db: DbSession) -> HealthOut:
    try:
        await db.execute(text("SELECT 1"))
        database = True
    except Exception:
        database = False
    report = await asyncio.to_thread(cleanup.disk_report, settings)
    storage_summary: dict[str, Any] = {
        "ok": bool(report.get("ok")),
        "free_bytes": report.get("free_bytes"),
        "min_free_bytes": report.get("min_free_bytes"),
    }
    worker: dict[str, Any] = {"status": "unknown", "last_heartbeat_at": None}
    queue = {"queued": 0, "running": 0}
    if database:
        agent = await db.get(Agent, WORKER_AGENT_ID)
        if agent is not None and agent.last_heartbeat_at is not None:
            age = (datetime.now(UTC) - agent.last_heartbeat_at).total_seconds()
            worker = {
                "status": "ok" if age <= settings.AGENT_STALE_SECONDS else "stale",
                "last_heartbeat_at": agent.last_heartbeat_at.isoformat(),
                "paused": agent.paused,
            }
        rows = await db.execute(
            select(MusicRenderJob.status, func.count())
            .where(MusicRenderJob.status.in_(("queued", "running")))
            .group_by(MusicRenderJob.status)
        )
        for s, n in rows.all():
            queue[str(s)] = int(n)
    ok = database and storage_summary["ok"] and worker["status"] == "ok"
    return HealthOut(
        status="ok" if ok else "degraded",
        enabled=settings.MUSIC_ENABLED,
        database=database,
        storage=storage_summary,
        worker=worker,
        queue=queue,
    )


@router.get("/categories", response_model=CategoryList)
async def categories(viewer: Read, settings: SettingsDep, db: DbSession) -> CategoryList:
    counts = await LibraryService(db, settings).category_counts(viewer)
    return CategoryList(
        items=[
            CategoryOut(id=cid, label=label, track_count=counts.get(cid, 0))
            for cid, label in CATEGORIES.items()
        ]
    )


# --- tracks ----------------------------------------------------------------------------------


def track_filters(
    q: Annotated[str | None, Query(max_length=200)] = None,
    provider: Annotated[str | None, Query(max_length=32)] = None,
    category: Annotated[str | None, Query(max_length=64)] = None,
    mood: Annotated[str | None, Query(max_length=40)] = None,
    genre: Annotated[str | None, Query(max_length=64)] = None,
    instrumental: bool | None = None,
    commercial_only: bool = False,
    min_duration_s: Annotated[float | None, Query(ge=0)] = None,
    max_duration_s: Annotated[float | None, Query(ge=0)] = None,
    min_bpm: Annotated[float | None, Query(ge=0)] = None,
    max_bpm: Annotated[float | None, Query(ge=0)] = None,
    min_energy: Annotated[float | None, Query(ge=0, le=1)] = None,
    max_energy: Annotated[float | None, Query(ge=0, le=1)] = None,
    status_: Annotated[str | None, Query(alias="status", max_length=16)] = None,
    sort: Annotated[str, Query(pattern="^(created|title|duration|bpm|energy|usage)$")] = "created",
    order: Annotated[str, Query(pattern="^(asc|desc)$")] = "desc",
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> TrackFilters:
    return TrackFilters.model_validate(
        {
            "q": q,
            "provider": provider,
            "category": category,
            "mood": mood,
            "genre": genre,
            "instrumental": instrumental,
            "commercial_only": commercial_only,
            "min_duration_s": min_duration_s,
            "max_duration_s": max_duration_s,
            "min_bpm": min_bpm,
            "max_bpm": max_bpm,
            "min_energy": min_energy,
            "max_energy": max_energy,
            "status": status_,
            "sort": sort,
            "order": order,
            "page": page,
            "page_size": page_size,
        }
    )


@router.get("/tracks", response_model=TrackPage)
async def list_tracks(
    viewer: Read,
    settings: SettingsDep,
    db: DbSession,
    filters: Annotated[TrackFilters, Depends(track_filters)],
) -> TrackPage:
    lib = LibraryService(db, settings)
    with music_errors():
        rows, total = await lib.list(filters, viewer)
    return TrackPage(
        items=[track_out(settings, t, viewer) for t in rows],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
    )


@router.get("/tracks/{track_id}", response_model=TrackOut)
async def get_track(
    track_id: uuid.UUID, viewer: Read, settings: SettingsDep, db: DbSession
) -> TrackOut:
    lib = LibraryService(db, settings)
    track = await lib.get(track_id, viewer)
    if track is None:
        raise _not_found()
    usage = (await lib.usage_summary([track.id], None if viewer.is_admin else viewer.client_id))[
        track.id
    ]
    return track_out(settings, track, viewer, with_waveform=True, usage=usage)


@router.get("/tracks/{track_id}/preview", response_class=Response)
async def preview(
    track_id: uuid.UUID, request: Request, viewer: Preview, settings: SettingsDep, db: DbSession
) -> Response:
    """The low-bitrate MP3 preview (never the master), with HTTP Range."""
    track = await LibraryService(db, settings).get(track_id, viewer)
    if track is None:
        raise _not_found()
    path = (
        storage.resolve_under(settings, track.preview_path, storage.previews_dir(settings))
        if track.preview_path
        else None
    )
    if path is None or not path.is_file():
        raise HTTPException(
            404, detail={"code": "preview_not_ready", "message": "the preview is not ready yet"}
        )
    return streaming.range_response(
        path,
        request.headers.get("range"),
        "audio/mpeg",
        if_range=request.headers.get("if-range"),
    )


def _ingest_out(settings: Any, track: Any, viewer: Viewer, created: bool) -> TrackIngestOut:
    return TrackIngestOut(
        track=track_out(settings, track, viewer),
        created=created,
        duplicate_of=None if created else track.id,
    )


@router.post(
    "/tracks/upload",
    response_model=TrackIngestOut,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "the same audio already exists (created: false)"}},
)
async def upload_track(
    request: Request,
    response: Response,
    viewer: Upload,
    settings: SettingsDep,
    db: DbSession,
    file: Annotated[UploadFile, File()],
    metadata: Annotated[str, Form(max_length=20_000)],
) -> TrackIngestOut:
    """Multipart: `file` (the audio) and `metadata` (JSON, TrackMetadataIn)."""
    try:
        meta = TrackMetadataIn.model_validate_json(metadata)
    except ValidationError as exc:
        raise HTTPException(
            422,
            detail={
                "code": "invalid_metadata",
                "message": "metadata is not valid TrackMetadataIn JSON",
                "errors": exc.errors(include_url=False, include_context=False, include_input=False),
            },
        ) from exc
    lib = LibraryService(db, settings)
    with music_errors():
        staged, sha, size = await lib.stage_upload(file)
        track, created = await lib.ingest(staged, sha, size, meta, viewer)
    if created:
        audit(
            db,
            request,
            viewer,
            "music_track_uploaded",
            track_id=track.id,
            sha256=sha,
            size_bytes=size,
            provider=meta.provider,
            visibility=track.visibility,
        )
    await db.commit()
    if created:
        await _wake(request, settings)
    else:
        response.status_code = status.HTTP_200_OK
    return _ingest_out(settings, track, viewer, created)


@router.post(
    "/tracks/import",
    response_model=TrackIngestOut,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "the same audio already exists (created: false)"}},
)
async def import_track(
    body: TrackImportIn,
    request: Request,
    response: Response,
    viewer: Upload,
    settings: SettingsDep,
    db: DbSession,
) -> TrackIngestOut:
    """An inbox file (admins only) or an https URL on a MUSIC_IMPORT_HOSTS host."""
    if body.inbox_file is not None and not viewer.is_admin:
        raise HTTPException(
            403,
            detail={"code": "inbox_requires_admin", "message": "inbox import is for admins"},
        )
    lib = LibraryService(db, settings)
    with music_errors():
        if body.inbox_file is not None:
            staged, sha, size = await lib.stage_inbox(body.inbox_file)
        else:
            assert body.url is not None  # TrackImportIn guarantees exactly one source
            staged, sha, size = await lib.stage_url(body.url)
        track, created = await lib.ingest(staged, sha, size, body.metadata, viewer)
    if created:
        audit(
            db,
            request,
            viewer,
            "music_track_imported",
            track_id=track.id,
            sha256=sha,
            size_bytes=size,
            provider=body.metadata.provider,
            source="inbox" if body.inbox_file is not None else "url",
            url_host=_host(body.url),
        )
    await db.commit()
    if created:
        await _wake(request, settings)
    else:
        response.status_code = status.HTTP_200_OK
    return _ingest_out(settings, track, viewer, created)


def _host(url: str | None) -> str | None:
    return urlsplit(url).hostname if url is not None else None


@router.patch("/tracks/{track_id}", response_model=TrackOut)
async def update_track(
    track_id: uuid.UUID,
    body: TrackUpdateIn,
    request: Request,
    viewer: Write,
    settings: SettingsDep,
    db: DbSession,
) -> TrackOut:
    lib = LibraryService(db, settings)
    track = await lib.get(track_id, viewer)
    if track is None:
        raise _not_found()
    with music_errors():
        track = await lib.update(track, body, viewer)
    audit(
        db,
        request,
        viewer,
        "music_track_updated",
        track_id=track.id,
        changed=sorted(body.model_dump(exclude_unset=True)),
    )
    await db.commit()
    return track_out(settings, track, viewer)


@router.delete(
    "/tracks/{track_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response
)
async def delete_track(
    track_id: uuid.UUID,
    request: Request,
    viewer: Delete,
    settings: SettingsDep,
    db: DbSession,
    purge: bool = False,
) -> Response:
    """Archive (files kept); `purge=true` (admins) deletes the row, master and preview."""
    lib = LibraryService(db, settings)
    track = await lib.get(track_id, viewer)
    if track is None:
        raise _not_found()
    tid, sha = track.id, track.sha256
    with music_errors():
        await lib.archive(track, viewer, purge=purge)
    audit(
        db,
        request,
        viewer,
        "music_track_purged" if purge else "music_track_archived",
        track_id=tid,
        sha256=sha,
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/tracks/{track_id}/usage", status_code=status.HTTP_204_NO_CONTENT, response_class=Response
)
async def record_usage(
    track_id: uuid.UUID, body: UsageIn, viewer: Render, settings: SettingsDep, db: DbSession
) -> Response:
    """Record a manual pick (e.g. Aquakart chose a track without a render): feeds the
    "recently used" rule of recommendations."""
    lib = LibraryService(db, settings)
    track = await lib.get(track_id, viewer)
    if track is None:
        raise _not_found()
    with music_errors():
        await lib.record_usage(
            track.id, viewer.client_id, body.context, external_ref=body.external_ref
        )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- recommendations -------------------------------------------------------------------------


@router.post("/recommend", response_model=RecommendOut)
async def recommend_tracks(
    body: RecommendIn, request: Request, viewer: Recommend, settings: SettingsDep, db: DbSession
) -> RecommendOut:
    gateway = (
        getattr(request.app.state, "ai", None)
        if settings.MUSIC_RECOMMEND_AI and body.use_ai
        else None
    )
    with music_errors():
        result = await recommend.recommend(db, settings, body, viewer, gateway=gateway)
    strategy = "deterministic+ai" if result.strategy == "deterministic+ai" else "deterministic"
    return RecommendOut(
        items=[
            RecommendationOut(
                rank=i,
                score=round(float(s.score), 4),
                track=track_out(settings, s.track, viewer),
                segment=Segment.model_validate(s.segment),
                reasons=list(s.reasons),
            )
            for i, s in enumerate(result.items, start=1)
        ],
        inferred_categories=list(result.inferred_categories),
        inferred_moods=list(result.inferred_moods),
        strategy=strategy,
        excluded_recent=result.excluded_recent,
    )


# --- renders ---------------------------------------------------------------------------------


@router.post(
    "/render",
    response_model=JobAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    responses={200: {"description": "replay of an earlier submission (created: false)"}},
)
async def submit_render(
    body: RenderIn,
    request: Request,
    response: Response,
    viewer: Render,
    settings: SettingsDep,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JobAccepted:
    if idempotency_key is not None and idempotency_key.strip() != body.idempotency_key:
        raise HTTPException(
            422,
            detail={
                "code": "idempotency_key_mismatch",
                "message": "the Idempotency-Key header differs from the body's idempotency_key",
            },
        )
    with music_errors():
        job, created = await jobs.submit(db, settings, viewer, body)
    if created:
        audit(
            db,
            request,
            viewer,
            "music_render_submitted",
            job_id=job.id,
            mode=body.mode,
            track_id=job.track_id,
            duration_s=body.output.duration_seconds,
            delivery=body.delivery.type,
        )
    await db.commit()
    if created:
        await _wake(request, settings)
    else:
        response.status_code = status.HTTP_200_OK
    return JobAccepted(job=jobs.job_out(settings, job), created=created)


@router.get("/jobs/{job_id}", response_model=JobOut)
async def get_job(
    job_id: uuid.UUID, viewer: Render, settings: SettingsDep, db: DbSession
) -> JobOut:
    job = await jobs.get_job(db, viewer, job_id)
    if job is None:
        raise _not_found("job")
    return jobs.job_out(settings, job)


@router.delete("/jobs/{job_id}", response_model=JobOut)
async def cancel_job(
    job_id: uuid.UUID, request: Request, viewer: Render, settings: SettingsDep, db: DbSession
) -> JobOut:
    """Queued: cancelled. Running: cancel requested. Finished: output removed (expired)."""
    job = await jobs.get_job(db, viewer, job_id)
    if job is None:
        raise _not_found("job")
    before = job.status
    with music_errors():
        job = await jobs.cancel_or_remove(db, settings, job)
    audit(
        db,
        request,
        viewer,
        "music_render_cancelled",
        job_id=job.id,
        status_before=before,
        status_after=job.status,
    )
    await db.commit()
    return jobs.job_out(settings, job)


# --- stats -----------------------------------------------------------------------------------


@router.get("/stats", response_model=StatsOut)
async def stats(viewer: Read, settings: SettingsDep, db: DbSession) -> StatsOut:
    lib_stats = await LibraryService(db, settings).stats(viewer)
    renders = await jobs.render_stats(db, viewer)
    storage_report = (
        await asyncio.to_thread(cleanup.disk_report, settings) if viewer.is_admin else None
    )
    return StatsOut(
        scope="global" if viewer.is_admin else "client",
        tracks=lib_stats.get("tracks", {}),
        renders=renders,
        usage=lib_stats.get("usage", {}),
        storage=storage_report,
    )


# --- public signed download ------------------------------------------------------------------


async def music_download_limited(request: Request, settings: SettingsDep) -> None:
    """Per-IP limit on the public signed download route."""
    if not settings.MUSIC_ENABLED:
        raise HTTPException(
            503, detail={"code": "music_disabled", "message": "the music service is off"}
        )
    ip = ClientInfo.from_request(request).ip or "unknown"
    bucket = hashlib.sha256(ip.encode()).hexdigest()[:24]
    limiter = BrokerRateLimiter(
        request.app.state.redis,
        "ratelimit:music:download",
        {bucket: [Window(60, settings.MUSIC_RATE_PER_MINUTE)]},
    )
    try:
        await limiter.acquire(bucket, max_wait=0)
    except RateLimitExceeded as exc:
        raise HTTPException(
            429,
            detail={"code": "rate_limited", "message": "too many downloads"},
            headers={"Retry-After": str(max(1, int(exc.wait_s + 0.999)))},
        ) from exc
    except Exception as exc:  # Redis down: the signature still guards the file
        log.warning("music_download_limit_unavailable", error=type(exc).__name__)


@router.get(
    "/renders/{job_id}/file",
    response_class=Response,
    dependencies=[Depends(music_download_limited)],
)
async def download_render(
    job_id: uuid.UUID,
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    exp: Annotated[int, Query(ge=0)],
    sig: Annotated[str, Query(min_length=16, max_length=128)],
) -> Response:
    """The rendered MP4, for whoever holds an unexpired signed URL (no API key)."""
    if not jobs.verify(settings, job_id, exp, sig):
        raise HTTPException(
            403, detail={"code": "invalid_signature", "message": "bad or expired link"}
        )
    job = await db.get(MusicRenderJob, job_id)
    path = jobs.output_file(settings, job) if job is not None else None
    if path is None:
        raise HTTPException(
            404, detail={"code": "not_available", "message": "this render is not available"}
        )
    return streaming.range_response(
        path,
        request.headers.get("range"),
        "video/mp4",
        headers={
            "Content-Disposition": f'attachment; filename="render-{job_id}.mp4"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
        if_range=request.headers.get("if-range"),
    )
