"""Render job service: submit, read, cancel/remove, signed download URLs, stats.

Postgres is the source of truth for job state; the Redis list (MUSIC_QUEUE_KEY) only wakes
the worker (app/workers/music.py), which claims jobs with FOR UPDATE SKIP LOCKED.

Safety rules:
- A client sees and touches only its own jobs (admins: every job).
- Submissions are idempotent per (client, idempotency_key): the same body returns the same
  job, a different body is a 409. The digest is SHA-256 of the canonical JSON of the request.
- Queue and per-client caps are checked under a transaction-scoped advisory lock, so two
  concurrent submissions cannot both slip under a cap.
- Outputs are only ever served through short-lived HMAC-SHA256 signed URLs, with a key
  derived from SECRET_KEY for this purpose only; verification is constant-time.
- Removing an output deletes only a directory that resolves inside DATA_ROOT/music/renders.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import shutil
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.music import ACTIVE_JOB_STATUSES, JOB_STATUSES, MusicClient, MusicRenderJob
from app.models.music import MusicTrack as _Track
from app.music import storage
from app.music.contracts import MusicError, Viewer
from app.schemas.music import JobOut, ProbeOut, RenderIn, RenderOutputOut

ENQUEUE_LOCK = "SELECT pg_advisory_xact_lock(hashtext('aureon.music_render_enqueue'))"
URL_KEY_LABEL = b"aureon.music.render-url.v1"
FINISHED = ("succeeded", "failed", "cancelled")
WAKE_LIST_MAX = 100


# --- digests and signatures ------------------------------------------------------------------


def request_digest(body: RenderIn) -> str:
    canonical = json.dumps(
        body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _url_key(settings: Settings) -> bytes:
    secret = settings.SECRET_KEY.get_secret_value().encode()
    return hmac.new(secret, URL_KEY_LABEL, hashlib.sha256).digest()


def sign(settings: Settings, job_id: uuid.UUID, exp: int) -> str:
    mac = hmac.new(_url_key(settings), f"{job_id}.{int(exp)}".encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(mac.digest()).rstrip(b"=").decode()


def verify(
    settings: Settings, job_id: uuid.UUID, exp: int, sig: str, now: float | None = None
) -> bool:
    if int(exp) < (time.time() if now is None else now):
        return False
    expected = sign(settings, job_id, exp)
    return hmac.compare_digest(expected.encode(), sig.encode())


# --- submit ----------------------------------------------------------------------------------


def _check_hosts(settings: Settings, body: RenderIn) -> None:
    from app.music import fetch

    urls = [i.url for i in body.images] + ([body.video.url] if body.video else [])
    if urls and not settings.MUSIC_FETCH_HOSTS:
        raise MusicError(
            "fetch_disabled",
            "fetching render inputs is disabled: set MUSIC_FETCH_HOSTS to the hosts that "
            "serve your images/videos",
            422,
        )
    for url in urls:
        fetch.check_url(url, settings.MUSIC_FETCH_HOSTS)
    if body.delivery.type == "put":
        assert body.delivery.url is not None
        if not settings.MUSIC_DELIVERY_HOSTS:
            raise MusicError(
                "delivery_disabled",
                "PUT delivery is disabled: set MUSIC_DELIVERY_HOSTS",
                422,
            )
        fetch.check_url(body.delivery.url, settings.MUSIC_DELIVERY_HOSTS)


async def _check_track(db: AsyncSession, viewer: Viewer, body: RenderIn) -> _Track | None:
    if body.music is None:
        return None
    from app.music import library, providers

    track: _Track | None = await db.scalar(
        select(_Track).where(_Track.id == body.music.track_id, library.visible_clause(viewer))
    )
    if track is None:
        raise MusicError("track_not_found", "music track not found", 404)
    if track.status != "ready":
        raise MusicError("track_not_ready", f"music track is {track.status}, not ready", 409)
    if body.commercial and not providers.eligible_for_commercial_use(track):
        problems = providers.licence_problems(track)
        raise MusicError(
            "licence_not_eligible",
            "track is not cleared for commercial use: " + "; ".join(problems or ["refused"]),
            422,
        )
    return track


async def _existing(db: AsyncSession, client_id: uuid.UUID, key: str) -> MusicRenderJob | None:
    found: MusicRenderJob | None = await db.scalar(
        select(MusicRenderJob).where(
            MusicRenderJob.client_id == client_id, MusicRenderJob.idempotency_key == key
        )
    )
    return found


async def submit(
    db: AsyncSession, settings: Settings, viewer: Viewer, body: RenderIn
) -> tuple[MusicRenderJob, bool]:
    """Queue a render. Returns (job, created). Runs inside the caller's transaction."""
    if viewer.client_id is None:
        raise MusicError(
            "client_required", "render jobs belong to a client application; use its API key", 403
        )
    client_id = viewer.client_id
    digest = request_digest(body)
    # Serialise submissions: idempotency, the queue cap and the per-client cap stay exact.
    await db.execute(text(ENQUEUE_LOCK))
    prior = await _existing(db, client_id, body.idempotency_key)
    if prior is not None:
        if prior.request_digest != digest:
            raise MusicError(
                "idempotency_conflict",
                "this idempotency_key was already used with a different request",
                409,
            )
        return prior, False

    if body.output.duration_seconds > settings.MUSIC_RENDER_MAX_SECONDS:
        raise MusicError(
            "duration_too_long",
            f"output may be at most {settings.MUSIC_RENDER_MAX_SECONDS:g} seconds",
            422,
        )
    n_inputs = len(body.images) + (1 if body.video else 0)
    if n_inputs > settings.MUSIC_RENDER_MAX_INPUTS:
        raise MusicError(
            "too_many_inputs", f"at most {settings.MUSIC_RENDER_MAX_INPUTS} inputs", 422
        )
    _check_hosts(settings, body)
    track = await _check_track(db, viewer, body)

    from app.music import cleanup

    refusal = await asyncio.to_thread(cleanup.write_refusal, settings, for_render=True)
    if refusal:
        raise MusicError("insufficient_storage", refusal, 507)

    queued = await db.scalar(
        select(func.count()).select_from(MusicRenderJob).where(MusicRenderJob.status == "queued")
    )
    if (queued or 0) >= settings.MUSIC_RENDER_QUEUE_MAX:
        raise MusicError("queue_full", "the render queue is full; retry later", 429)
    client_cap = await db.scalar(
        select(MusicClient.max_active_renders).where(MusicClient.id == client_id)
    )
    cap = client_cap or settings.MUSIC_RENDER_MAX_ACTIVE_PER_CLIENT
    active = await db.scalar(
        select(func.count())
        .select_from(MusicRenderJob)
        .where(
            MusicRenderJob.client_id == client_id,
            MusicRenderJob.status.in_(ACTIVE_JOB_STATUSES),
        )
    )
    if (active or 0) >= cap:
        raise MusicError(
            "too_many_active_jobs", f"at most {cap} queued or running renders per client", 429
        )

    job = MusicRenderJob(
        client_id=client_id,
        idempotency_key=body.idempotency_key,
        request_digest=digest,
        spec=body.model_dump(mode="json"),
        track_id=track.id if track is not None else None,
        max_attempts=settings.MUSIC_RENDER_MAX_ATTEMPTS,
        timeout_seconds=settings.MUSIC_RENDER_TIMEOUT_SECONDS,
        delivery={"type": body.delivery.type, "status": "pending"},
    )
    db.add(job)
    await db.flush()
    await db.refresh(job)
    return job, True


# --- read / cancel / remove ------------------------------------------------------------------


async def get_job(db: AsyncSession, viewer: Viewer, job_id: uuid.UUID) -> MusicRenderJob | None:
    q = select(MusicRenderJob).where(MusicRenderJob.id == job_id)
    if not viewer.is_admin:
        if viewer.client_id is None:
            return None
        q = q.where(MusicRenderJob.client_id == viewer.client_id)
    found: MusicRenderJob | None = await db.scalar(q)
    return found


def _remove_job_dir(settings: Settings, job_id: uuid.UUID) -> None:
    root = storage.renders_dir(settings).resolve()
    target = storage.render_job_dir(settings, job_id).resolve()
    if target == root or not target.is_relative_to(root):
        return
    shutil.rmtree(target, ignore_errors=True)


async def cancel_or_remove(
    db: AsyncSession, settings: Settings, job: MusicRenderJob
) -> MusicRenderJob:
    """queued -> cancelled now; running -> cancel_requested (the worker stops FFmpeg);
    finished -> output removed and status "expired"; expired -> unchanged."""
    # Branch on the status as read: the updates below sync job.status in the session.
    status = job.status
    if status == "queued":
        await db.execute(
            update(MusicRenderJob)
            .where(MusicRenderJob.id == job.id, MusicRenderJob.status == "queued")
            .values(
                status="cancelled",
                cancel_requested=True,
                finished_at=func.now(),
                updated_at=func.now(),
            )
        )
    if status in ("queued", "running"):
        # Also covers a job the worker claimed between our read and the update above.
        await db.execute(
            update(MusicRenderJob)
            .where(MusicRenderJob.id == job.id, MusicRenderJob.status == "running")
            .values(cancel_requested=True, updated_at=func.now())
        )
    elif status in FINISHED:
        await asyncio.to_thread(_remove_job_dir, settings, job.id)
        await db.execute(
            update(MusicRenderJob)
            .where(MusicRenderJob.id == job.id, MusicRenderJob.status.in_(FINISHED))
            .values(status="expired", expires_at=func.now(), updated_at=func.now())
        )
    fresh = await db.get(MusicRenderJob, job.id, populate_existing=True)
    return fresh if fresh is not None else job


# --- presentation ----------------------------------------------------------------------------


def _output_file(settings: Settings, job: MusicRenderJob) -> Path | None:
    if not job.output_path:
        return None
    path = storage.resolve_under(settings, job.output_path, storage.renders_dir(settings))
    return path if path is not None and path.is_file() else None


def _probe_out(raw: dict[str, Any]) -> ProbeOut | None:
    if not raw:
        return None
    try:
        return ProbeOut.model_validate(raw)
    except ValueError:
        return None


def job_out(settings: Settings, job: MusicRenderJob, now: datetime | None = None) -> JobOut:
    spec = job.spec or {}
    delivery_type = (spec.get("delivery") or {}).get("type", "signed_url")
    output: RenderOutputOut | None = None
    if job.status in ("succeeded", "expired") or job.output_size is not None:
        url: str | None = None
        url_exp: datetime | None = None
        now = now or datetime.now(UTC)
        if (
            job.status == "succeeded"
            and delivery_type == "signed_url"
            and _output_file(settings, job) is not None
        ):
            exp_dt = now + timedelta(seconds=settings.MUSIC_URL_TTL_SECONDS)
            if job.expires_at is not None:
                exp_dt = min(exp_dt, job.expires_at)
            if exp_dt > now:
                exp = int(exp_dt.timestamp())
                base = settings.MUSIC_PUBLIC_BASE_URL.rstrip("/")
                url = (
                    f"{base}/api/v1/music/renders/{job.id}/file"
                    f"?exp={exp}&sig={sign(settings, job.id, exp)}"
                )
                url_exp = datetime.fromtimestamp(exp, UTC)
        output = RenderOutputOut(
            url=url,
            url_expires_at=url_exp,
            size_bytes=job.output_size,
            sha256=job.output_sha256,
            probe=_probe_out(job.output_probe or {}),
        )
    return JobOut(
        id=job.id,
        status=job.status,
        progress=job.progress,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        cancel_requested=job.cancel_requested,
        mode=str(spec.get("mode", "")),
        track_id=job.track_id,
        error_code=job.error_code,
        error=job.error,
        output=output,
        delivery=dict(job.delivery or {}),
        external_ref=spec.get("external_ref"),
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        expires_at=job.expires_at,
    )


def output_file(settings: Settings, job: MusicRenderJob) -> Path | None:
    """The MP4 to serve for a verified signed URL (succeeded jobs only)."""
    if job.status != "succeeded":
        return None
    return _output_file(settings, job)


# --- queue and stats -------------------------------------------------------------------------


async def wake(redis: Any, settings: Settings) -> None:
    await redis.lpush(settings.MUSIC_QUEUE_KEY, "1")
    await redis.ltrim(settings.MUSIC_QUEUE_KEY, 0, WAKE_LIST_MAX - 1)


async def render_stats(db: AsyncSession, viewer: Viewer) -> dict[str, Any]:
    # Admin: global. A client: its own jobs only.
    scope: list[Any] = []
    if not viewer.is_admin:
        scope.append(MusicRenderJob.client_id == viewer.client_id)
    rows = await db.execute(
        select(MusicRenderJob.status, func.count()).where(*scope).group_by(MusicRenderJob.status)
    )
    by_status = dict.fromkeys(JOB_STATUSES, 0)
    for status, n in rows.all():
        by_status[str(status)] = int(n)
    since = datetime.now(UTC) - timedelta(days=30)
    recent = [*scope, MusicRenderJob.created_at >= since]
    total = await db.scalar(select(func.count()).select_from(MusicRenderJob).where(*recent))
    ok = await db.scalar(
        select(func.count())
        .select_from(MusicRenderJob)
        .where(*recent, MusicRenderJob.status.in_(("succeeded", "expired")))
    )
    failed = await db.scalar(
        select(func.count())
        .select_from(MusicRenderJob)
        .where(*recent, MusicRenderJob.status == "failed")
    )
    avg = await db.scalar(
        select(
            func.avg(func.extract("epoch", MusicRenderJob.finished_at - MusicRenderJob.started_at))
        ).where(
            *recent,
            MusicRenderJob.status.in_(("succeeded", "expired")),
            MusicRenderJob.started_at.is_not(None),
            MusicRenderJob.finished_at.is_not(None),
        )
    )
    return {
        "by_status": by_status,
        "active": by_status["queued"] + by_status["running"],
        "last_30_days": {
            "total": int(total or 0),
            "succeeded": int(ok or 0),
            "failed": int(failed or 0),
            "avg_render_seconds": round(float(avg), 1) if avg is not None else None,
        },
    }
