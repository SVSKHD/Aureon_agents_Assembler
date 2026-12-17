"""Music worker: analyses new tracks and runs FFmpeg render jobs.

    python -m app.workers.music

- Refuses to start unless DATA_ROOT is mounted (marker file) and ffmpeg/ffprobe run.
- Renders run in MUSIC_RENDER_CONCURRENCY asyncio slots; each claims the oldest queued job
  with FOR UPDATE SKIP LOCKED. The Redis list MUSIC_QUEUE_KEY only wakes the worker; a lost
  wake-up is covered by polling every MUSIC_POLL_SECONDS.
- Several instances may run side by side: claims use SKIP LOCKED and a running job carries a
  lease (`locked_until`, renewed while it runs), so recovery only touches jobs whose lease has
  lapsed (a crashed worker). No global Redis lock is needed.
- Recovery: a lapsed running job with attempts >= max_attempts fails ("worker stopped"),
  otherwise it is requeued. Tracks left mid-analysis stay "pending" and are re-picked.
- Cancel: `cancel_requested` is polled every MUSIC_POLL_SECONDS and kills FFmpeg.
- SIGTERM: stop claiming, stop running renders and requeue them without consuming an attempt.
- Clients never see FFmpeg stderr: jobs carry a stable error_code and a short message; the
  detail goes to the log.
- Input files are always removed after a run; only output.mp4 of a successful job is kept
  (until cleanup expires it). Library masters are only ever read.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import shutil
import signal
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.registry import AgentRegistry, AgentSpec, Heartbeat
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.db.session import build_engine, build_sessionmaker
from app.models.music import MusicRenderJob, MusicTrack
from app.music import analysis, cleanup, fetch, media, render, scopes, storage
from app.music.contracts import MediaError, MediaProbe, MusicError, RenderError
from app.music.library import LibraryService
from app.schemas.music import RenderIn
from app.services.health import check_data_root

log = get_logger("worker.music")

MUSIC = AgentSpec("music", "Music library and renderer", "media")
LEASE_SECONDS = 120
LEASE_RENEW_SECONDS = 30
PROGRESS_EVERY_SECONDS = 2.0
CLEANUP_EVERY_SECONDS = 600.0
TRACK_MAX_ATTEMPTS = 3
# A pending track claimed by another worker is left alone this long before it is re-picked.
TRACK_RECLAIM_AFTER = timedelta(minutes=10)
ERROR_MESSAGE_MAX = 300


class _Stop(Exception):
    """Internal: the run ended early (cancel or shutdown)."""


class _Failed(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def _short(msg: str) -> str:
    first = msg.strip().splitlines()[0] if msg.strip() else ""
    return first[:ERROR_MESSAGE_MAX]


def probe_dict(probe: MediaProbe) -> dict[str, Any]:
    """The ProbeOut shape stored in render_jobs.output_probe."""
    v, a = probe.video, probe.audio
    return {
        "duration_seconds": round(probe.duration_s, 3),
        "width": v.width if v else None,
        "height": v.height if v else None,
        "fps": v.fps if v else None,
        "video_codec": v.codec_name if v else None,
        "pix_fmt": v.pix_fmt if v else None,
        "audio_codec": a.codec_name if a else None,
        "audio_profile": a.profile if a else None,
        "sample_rate": a.sample_rate if a else None,
        "audio_bitrate_kbps": (a.bit_rate // 1000) if a and a.bit_rate else None,
        "format_name": probe.format_name,
        "faststart": probe.faststart,
    }


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _clear_dir(work: Path, keep: str | None) -> None:
    """Remove the work dir (keep=None) or everything in it except `keep`."""
    if not work.exists():
        return
    if keep is None:
        shutil.rmtree(work, ignore_errors=True)
        return
    for child in work.iterdir():
        if child.name == keep:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


class MusicWorker:
    def __init__(
        self,
        settings: Settings,
        maker: async_sessionmaker[AsyncSession],
        registry: AgentRegistry | None = None,
    ) -> None:
        self.settings = settings
        self.maker = maker
        self.registry = registry
        self.stopping = asyncio.Event()
        self.paused = False
        self.worker_id = f"{socket.gethostname()[:40]}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.running: dict[uuid.UUID, asyncio.Task[str]] = {}
        self.analysing: uuid.UUID | None = None
        self.last_cleanup = 0.0

    # --- recovery -------------------------------------------------------------------------

    async def recover(self) -> int:
        """Handle running jobs whose lease lapsed (their worker died). Returns requeued count."""
        lapsed = or_(
            MusicRenderJob.locked_until.is_(None), MusicRenderJob.locked_until < func.now()
        )
        async with self.maker() as db, db.begin():
            await db.execute(
                update(MusicRenderJob)
                .where(
                    MusicRenderJob.status == "running",
                    lapsed,
                    MusicRenderJob.attempts >= MusicRenderJob.max_attempts,
                )
                .values(
                    status="failed",
                    error_code="worker_stopped",
                    error="worker stopped during the render",
                    finished_at=func.now(),
                    lease_owner=None,
                    locked_until=None,
                    updated_at=func.now(),
                )
            )
            requeued = await db.execute(
                update(MusicRenderJob)
                .where(MusicRenderJob.status == "running", lapsed)
                .values(
                    status="queued",
                    progress=0,
                    started_at=None,
                    lease_owner=None,
                    locked_until=None,
                    updated_at=func.now(),
                )
            )
        n = int(requeued.rowcount or 0)  # type: ignore[attr-defined]
        if n:
            log.info("music_recovered", requeued=n)
        return n

    # --- job state ------------------------------------------------------------------------

    async def claim(self) -> MusicRenderJob | None:
        async with self.maker() as db, db.begin():
            next_id = (
                select(MusicRenderJob.id)
                .where(
                    MusicRenderJob.status == "queued",
                    MusicRenderJob.cancel_requested.is_(False),
                )
                .order_by(MusicRenderJob.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            job: MusicRenderJob | None = await db.scalar(
                update(MusicRenderJob)
                .where(MusicRenderJob.id == next_id)
                .values(
                    status="running",
                    attempts=MusicRenderJob.attempts + 1,
                    progress=0,
                    started_at=func.now(),
                    finished_at=None,
                    lease_owner=self.worker_id,
                    locked_until=func.now() + timedelta(seconds=LEASE_SECONDS),
                    updated_at=func.now(),
                )
                .returning(MusicRenderJob)
            )
            return job

    async def _set(self, job_id: uuid.UUID, **values: Any) -> None:
        async with self.maker() as db, db.begin():
            await db.execute(
                update(MusicRenderJob)
                .where(MusicRenderJob.id == job_id)
                .values(updated_at=func.now(), **values)
            )

    async def _cancel_requested(self, job_id: uuid.UUID) -> bool:
        async with self.maker() as db:
            flag = await db.scalar(
                select(MusicRenderJob.cancel_requested).where(MusicRenderJob.id == job_id)
            )
        return bool(flag)

    # --- render ---------------------------------------------------------------------------

    async def _watch(
        self,
        job_id: uuid.UUID,
        cancel: asyncio.Event,
        reason: dict[str, str],
        progress: dict[str, int],
    ) -> None:
        """Poll the cancel flag, renew the lease, persist progress (at most every ~2 s)."""
        saved, last_write, last_lease = -1, 0.0, time.monotonic()
        while not cancel.is_set():
            await asyncio.sleep(min(self.settings.MUSIC_POLL_SECONDS, PROGRESS_EVERY_SECONDS))
            if self.stopping.is_set():
                reason["why"] = "shutdown"
                cancel.set()
                return
            try:
                if await self._cancel_requested(job_id):
                    reason["why"] = "cancelled"
                    cancel.set()
                    return
                values: dict[str, Any] = {}
                now = time.monotonic()
                if progress["now"] != saved and now - last_write >= PROGRESS_EVERY_SECONDS:
                    values["progress"] = progress["now"]
                    saved, last_write = progress["now"], now
                if now - last_lease >= LEASE_RENEW_SECONDS:
                    values["locked_until"] = func.now() + timedelta(seconds=LEASE_SECONDS)
                    last_lease = now
                if values:
                    await self._set(job_id, **values)
            except Exception as exc:  # a DB hiccup must not kill a render
                log.warning("music_watch_failed", job_id=str(job_id), error=type(exc).__name__)

    async def _prepare_inputs(
        self, spec: RenderIn, work: Path, cancel: asyncio.Event
    ) -> tuple[list[Path], bool]:
        urls = [i.url for i in spec.images] if spec.mode != "video" else []
        if spec.mode == "video":
            assert spec.video is not None
            urls = [spec.video.url]
        paths: list[Path] = []
        source_has_audio = False
        for n, url in enumerate(urls):
            if cancel.is_set():
                raise _Stop
            dest = work / f"input-{n}"  # never trust the remote name or extension
            await fetch.download(
                url,
                dest,
                allowed_hosts=self.settings.MUSIC_FETCH_HOSTS,
                max_bytes=self.settings.MUSIC_FETCH_MAX_BYTES,
            )
            if spec.mode == "video":
                probe = await media.validate_video(self.settings, dest)
                source_has_audio = probe.audio is not None
            else:
                await media.validate_image(self.settings, dest)
            paths.append(dest)
        return paths, source_has_audio

    async def _music(self, spec: RenderIn) -> tuple[MusicTrack | None, Path | None, float]:
        if spec.music is None:
            return None, None, 0.0
        async with self.maker() as db:
            track: MusicTrack | None = await db.get(MusicTrack, spec.music.track_id)
        if track is None or track.status != "ready":
            raise _Failed(
                "track_unavailable", "the music track is no longer available", retryable=False
            )
        path = storage.resolve_under(
            self.settings, track.storage_path, storage.library_dir(self.settings)
        )
        if path is None or not await asyncio.to_thread(path.is_file):
            raise _Failed("track_missing", "the music file is missing", retryable=False)
        if spec.music.start_seconds is not None:
            start = float(spec.music.start_seconds)
        else:
            dur_ms = int(spec.output.duration_seconds * 1000)
            total_ms = int(track.duration_ms or 0)
            seg = analysis.best_segment(list(track.segments or []), dur_ms, total_ms)
            start = float(seg.get("start_ms", 0)) / 1000
        total_s = (track.duration_ms or 0) / 1000
        if total_s and start >= total_s:
            start = 0.0
        return track, path, start

    async def _deliver(self, spec: RenderIn, output: Path) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        if spec.delivery.type != "put":
            return {"type": "signed_url", "status": "ready", "delivered_at": None}
        assert spec.delivery.url is not None
        try:
            status = await fetch.upload_put(
                spec.delivery.url,
                output,
                allowed_hosts=self.settings.MUSIC_DELIVERY_HOSTS,
                content_type=spec.delivery.content_type,
            )
        except MusicError as exc:
            retry = bool(getattr(exc, "retryable", False))
            raise _Failed("delivery_failed", _short(exc.message), retryable=retry) from exc
        if 200 <= status < 300:
            return {
                "type": "put",
                "status": "delivered",
                "http_status": status,
                "delivered_at": now,
            }
        raise _Failed("delivery_failed", f"upload answered HTTP {status}", retryable=status >= 500)

    async def process(self, job: MusicRenderJob) -> str:
        """Run one claimed job to an outcome. Returns the final status (or "requeued")."""
        settings = self.settings
        work = storage.render_job_dir(settings, job.id)
        cancel = asyncio.Event()
        reason: dict[str, str] = {}
        progress = {"now": 0}
        started = time.monotonic()
        log.info("music_job_started", job_id=str(job.id), attempt=job.attempts)
        watcher = asyncio.create_task(self._watch(job.id, cancel, reason, progress))
        outcome = "failed"
        error: _Failed | None = None
        try:
            spec = RenderIn.model_validate(job.spec)
            await asyncio.to_thread(work.mkdir, parents=True, exist_ok=True, mode=0o750)
            inputs, source_has_audio = await self._prepare_inputs(spec, work, cancel)
            track, music_path, start = await self._music(spec)
            if cancel.is_set():
                raise _Stop
            plan = render.build_plan(
                settings,
                spec,
                work_dir=work,
                inputs=inputs,
                music=music_path,
                music_start_s=start,
                music_duration_s=(track.duration_ms / 1000)
                if track is not None and track.duration_ms
                else None,
                source_has_audio=source_has_audio,
            )

            def on_progress(pct: int) -> None:
                progress["now"] = max(progress["now"], min(99, pct))

            await render.execute(
                settings,
                plan,
                on_progress=on_progress,
                cancel=cancel,
                timeout_s=float(job.timeout_seconds or settings.MUSIC_RENDER_TIMEOUT_SECONDS),
            )
            probe = await media.probe(settings, plan.output)
            problems = render.validate_output(probe, spec)
            if problems:
                log.error("music_output_invalid", job_id=str(job.id), problems=problems)
                raise _Failed("output_invalid", _short("; ".join(problems)), retryable=False)
            sha, size = await asyncio.to_thread(_sha256_file, plan.output)
            await asyncio.to_thread(_clear_dir, work, render.OUTPUT_NAME)
            delivery = await self._deliver(spec, plan.output)
            now = datetime.now(UTC)
            await self._set(
                job.id,
                status="succeeded",
                progress=100,
                finished_at=now,
                expires_at=now + timedelta(hours=settings.MUSIC_RENDER_TTL_HOURS),
                output_path=storage.render_output_relpath(job.id),
                output_size=size,
                output_sha256=sha,
                output_probe=probe_dict(probe),
                delivery=delivery,
                error_code=None,
                error=None,
                lease_owner=None,
                locked_until=None,
            )
            outcome = "succeeded"
            if track is not None:
                await self._record_usage(job, track.id, spec)
        except _Stop:
            outcome = "requeued" if reason.get("why") == "shutdown" else "cancelled"
        except _Failed as exc:
            error = exc
        except RenderError as exc:
            if exc.code == "cancelled" or cancel.is_set():
                outcome = "requeued" if reason.get("why") == "shutdown" else "cancelled"
            else:
                error = _Failed(exc.code, _short(exc.message), retryable=exc.retryable)
                log.warning(
                    "music_render_error",
                    job_id=str(job.id),
                    code=exc.code,
                    detail=exc.message[-2000:],
                )
        except MusicError as exc:  # FetchError / MediaError while preparing inputs
            retry = bool(getattr(exc, "retryable", False))
            error = _Failed(exc.code, _short(exc.message), retryable=retry)
            log.warning("music_input_error", job_id=str(job.id), code=exc.code)
        except Exception as exc:
            log.exception("music_job_crashed", job_id=str(job.id))
            error = _Failed("internal_error", type(exc).__name__, retryable=False)
        finally:
            cancel.set()
            watcher.cancel()
            with contextlib.suppress(BaseException):
                await watcher

        if outcome != "succeeded":
            await asyncio.to_thread(_clear_dir, work, None)
        if outcome == "requeued":
            await self._set(
                job.id,
                status="queued",
                progress=0,
                started_at=None,
                attempts=func.greatest(MusicRenderJob.attempts - 1, 0),
                lease_owner=None,
                locked_until=None,
            )
        elif outcome == "cancelled":
            await self._set(
                job.id,
                status="cancelled",
                finished_at=func.now(),
                error_code="cancelled",
                error="cancelled on request",
                lease_owner=None,
                locked_until=None,
            )
        elif error is not None:
            retry = error.retryable and job.attempts < job.max_attempts
            outcome = "queued" if retry else "failed"
            values: dict[str, Any] = {
                "error_code": error.code,
                "error": error.message,
                "lease_owner": None,
                "locked_until": None,
            }
            if error.code == "delivery_failed":
                values["delivery"] = {
                    "type": "put",
                    "status": "failed",
                    "detail": error.message,
                    "delivered_at": None,
                }
            if retry:
                await self._set(job.id, status="queued", progress=0, started_at=None, **values)
            else:
                await self._set(job.id, status="failed", finished_at=func.now(), **values)
        log.info(
            "music_job_finished",
            job_id=str(job.id),
            outcome=outcome,
            error_code=error.code if error else None,
            seconds=round(time.monotonic() - started, 1),
        )
        return outcome

    async def _record_usage(self, job: MusicRenderJob, track_id: uuid.UUID, spec: RenderIn) -> None:
        try:
            async with self.maker() as db, db.begin():
                await LibraryService(db, self.settings).record_usage(
                    track_id,
                    job.client_id,
                    "render",
                    job_id=job.id,
                    external_ref=spec.external_ref,
                )
        except Exception:  # usage is bookkeeping; the render already succeeded
            log.exception("music_usage_failed", job_id=str(job.id))

    async def run_once(self) -> bool:
        """Claim and process one job inline. Returns False when the queue was empty."""
        job = await self.claim()
        if job is None:
            return False
        await self.process(job)
        return True

    # --- track analysis -------------------------------------------------------------------

    async def claim_track(self) -> MusicTrack | None:
        cutoff = datetime.now(UTC) - TRACK_RECLAIM_AFTER
        async with self.maker() as db, db.begin():
            next_id = (
                select(MusicTrack.id)
                .where(
                    MusicTrack.status == "pending",
                    MusicTrack.attempts < TRACK_MAX_ATTEMPTS,
                    or_(MusicTrack.attempts == 0, MusicTrack.updated_at < cutoff),
                )
                .order_by(MusicTrack.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            track: MusicTrack | None = await db.scalar(
                update(MusicTrack)
                .where(MusicTrack.id == next_id)
                .values(attempts=MusicTrack.attempts + 1, updated_at=func.now())
                .returning(MusicTrack)
            )
            return track

    async def _set_track(self, track_id: uuid.UUID, **values: Any) -> None:
        async with self.maker() as db, db.begin():
            await db.execute(
                update(MusicTrack)
                .where(MusicTrack.id == track_id, MusicTrack.status == "pending")
                .values(updated_at=func.now(), **values)
            )

    async def analyse_track(self, track: MusicTrack) -> str:
        """Validate, analyse and preview one pending track. Returns its new status."""
        settings = self.settings
        self.analysing = track.id
        try:
            path = storage.resolve_under(
                settings, track.storage_path, storage.library_dir(settings)
            )
            if path is None or not await asyncio.to_thread(path.is_file):
                await self._set_track(
                    track.id, status="rejected", status_reason="master file missing"
                )
                return "rejected"
            try:
                info = await media.validate_audio(settings, path)
            except MediaError as exc:
                if exc.retryable and track.attempts < TRACK_MAX_ATTEMPTS:
                    return "pending"
                await self._set_track(
                    track.id, status="rejected", status_reason=_short(exc.message)
                )
                return "rejected"
            try:
                result = await analysis.analyze_file(settings, path)
                preview_rel = storage.preview_relpath(track.id)
                await media.make_preview(settings, path, settings.DATA_ROOT / preview_rel)
            except Exception as exc:
                log.warning("music_analysis_failed", track_id=str(track.id), error=str(exc)[:500])
                if track.attempts >= TRACK_MAX_ATTEMPTS:
                    await self._set_track(
                        track.id, status="rejected", status_reason="analysis failed"
                    )
                    return "rejected"
                return "pending"
            values: dict[str, Any] = {
                "duration_ms": round(info.duration_s * 1000),
                "audio_format": info.audio_format,
                "codec": info.codec,
                "bitrate_kbps": info.bitrate_kbps,
                "sample_rate": info.sample_rate,
                "channels": info.channels,
                "loudness_db": Decimal(str(round(result.loudness_db, 2))),
                "waveform": result.waveform,
                "segments": result.segments,
                "analysis": {
                    "features": result.features,
                    "suggested_categories": result.suggested_categories,
                    "suggested_moods": result.suggested_moods,
                    "bpm": result.bpm,
                    "energy": result.energy,
                },
                "analysis_version": scopes.ANALYSIS_VERSION,
                "preview_path": preview_rel,
                "status": "ready",
                "status_reason": None,
            }
            if track.bpm is None and result.bpm is not None:  # an admin-supplied value wins
                values["bpm"] = Decimal(str(round(result.bpm, 2)))
            if track.energy is None:
                values["energy"] = Decimal(str(round(min(1.0, max(0.0, result.energy)), 3)))
            await self._set_track(track.id, **values)
            log.info("music_track_ready", track_id=str(track.id))
            return "ready"
        finally:
            self.analysing = None

    # --- main loop ------------------------------------------------------------------------

    def _reap(self) -> None:
        for job_id, task in list(self.running.items()):
            if task.done():
                self.running.pop(job_id, None)
                if not task.cancelled() and task.exception() is not None:
                    log.error(
                        "music_task_crashed", job_id=str(job_id), error=repr(task.exception())
                    )

    async def tick(self) -> bool:
        """Fill free slots. Returns True when it started any work."""
        self._reap()
        started = False
        if self.stopping.is_set() or self.paused:
            return False
        while len(self.running) < self.settings.MUSIC_RENDER_CONCURRENCY:
            job = await self.claim()
            if job is None:
                break
            self.running[job.id] = asyncio.create_task(self.process(job), name=f"render:{job.id}")
            started = True
        if len(self.running) < self.settings.MUSIC_RENDER_CONCURRENCY and self.analysing is None:
            track = await self.claim_track()
            if track is not None:
                try:
                    await self.analyse_track(track)
                except Exception:
                    log.exception("music_track_crashed", track_id=str(track.id))
                started = True
        if time.monotonic() - self.last_cleanup >= CLEANUP_EVERY_SECONDS:
            self.last_cleanup = time.monotonic()
            try:
                report = await cleanup.cleanup_once(self.settings, self.maker)
                await self.recover()  # leases of crashed peer workers
                log.info("music_cleanup", **report)
            except Exception:
                log.exception("music_cleanup_failed")
        return started

    async def serve(self, redis: Redis | None) -> None:
        while not self.stopping.is_set():
            try:
                busy = await self.tick()
            except Exception:  # DB briefly down: keep the process alive and retry
                log.exception("music_tick_failed")
                busy = False
            if busy:
                continue
            if redis is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stopping.wait(), self.settings.MUSIC_POLL_SECONDS)
                continue
            # redis-py raises its own TimeoutError when a blocking pop finds nothing.
            with contextlib.suppress(asyncio.TimeoutError, RedisTimeoutError):
                await redis.blpop(
                    [self.settings.MUSIC_QUEUE_KEY], timeout=self.settings.MUSIC_POLL_SECONDS
                )

    async def drain(self, grace_s: float) -> None:
        """After `stopping`: give running renders time to requeue themselves."""
        tasks = list(self.running.values())
        if tasks:
            await asyncio.wait(tasks, timeout=grace_s)
        for t in tasks:
            if not t.done():
                t.cancel()
        self._reap()


async def _tool_works(path: str) -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            path,
            "-version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return await asyncio.wait_for(proc.wait(), 15) == 0
    except (OSError, TimeoutError):
        return False


async def main() -> int:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    check_data_root(settings)  # refuse to run without the HDD
    for tool in (settings.MUSIC_FFMPEG_PATH, settings.MUSIC_FFPROBE_PATH):
        if not await _tool_works(tool):
            log.error("music_tool_missing", tool=tool)
            return 1
    storage.ensure_dirs(settings)
    engine = build_engine(settings)
    redis = Redis.from_url(settings.REDIS_URL)
    maker = build_sessionmaker(engine)
    worker = MusicWorker(settings, maker, AgentRegistry(maker))

    def state() -> tuple[str, dict[str, Any]]:
        busy = bool(worker.running) or worker.analysing is not None
        return (
            "busy" if busy else "idle",
            {
                "renders": [str(j) for j in worker.running],
                "analysing": str(worker.analysing) if worker.analysing else None,
                "slots": settings.MUSIC_RENDER_CONCURRENCY,
                "worker_id": worker.worker_id,
            },
        )

    def on_paused(p: bool) -> None:
        worker.paused = p

    assert worker.registry is not None
    heartbeat = Heartbeat(
        worker.registry, MUSIC, settings.AGENT_HEARTBEAT_SECONDS, state, on_paused
    )
    heartbeat.start()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stopping.set)
    log.info("music_worker_started", worker_id=worker.worker_id)
    try:
        await worker.recover()
        serve = asyncio.create_task(worker.serve(redis))
        await worker.stopping.wait()
        await worker.drain(settings.MUSIC_POLL_SECONDS * 5 + 5)
        serve.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await serve
    finally:
        await heartbeat.stop()
        await redis.aclose()
        await engine.dispose()
        log.info("music_worker_stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
