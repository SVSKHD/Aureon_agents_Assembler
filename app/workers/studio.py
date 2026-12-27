"""Spasta Studio worker: python -m app.workers.studio (docs/54-studio.md).

Runs leased jobs from studio.jobs in independent lanes, so slow work of one kind never holds up
another, and within a lane every brand has its own slot. A handler does its slow work without a
transaction and returns an `Outcome`; its database changes and the job's end are committed
together, and only while the lease is still held. A worker that was presumed dead therefore
cannot write a late result over its successor's.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.registry import AgentRegistry, AgentSpec, Heartbeat
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.db.session import build_engine, build_sessionmaker
from app.models.studio import StudioJob
from app.services import audit
from app.services.audit import ClientInfo
from app.services.health import check_data_root
from app.studio import importer, jobs
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettings, studio_settings

log = get_logger("worker.studio")

STUDIO = AgentSpec("studio", "Spasta Studio worker", "media")
POLL_SECONDS = 3.0
LEASE_SECONDS = 180
# Also the shortest time between two progress writes: the database is on a slow disk.
BEAT_SECONDS = 15.0

Apply = Callable[[AsyncSession], Awaitable[dict[str, Any] | None]]


class RetryLater(Exception):
    """A temporary problem: queue the job again with backoff."""

    def __init__(self, code: str, message: str, delay_s: int | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.delay_s = code, message, delay_s


class NeedsReview(Exception):
    """The outcome of paid or external work is unknown: never repeat it automatically."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class Cancelled(Exception):
    """The person cancelled the job and the handler stopped."""


@dataclass(slots=True)
class Outcome:
    result: dict[str, Any]
    # Database changes, committed together with the job's end. May return the final result.
    apply: Apply | None = None


@dataclass
class JobRun:
    job: StudioJob
    settings: Settings
    studio: StudioSettings
    files: StudioFiles
    maker: async_sessionmaker[AsyncSession]
    progress: int = 0
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    lost: asyncio.Event = field(default_factory=asyncio.Event)

    def check(self) -> None:
        if self.cancel.is_set() or self.lost.is_set():
            raise Cancelled


Handler = Callable[[JobRun], Awaitable[Outcome]]


@dataclass(frozen=True, slots=True)
class Lane:
    name: str
    handlers: dict[str, Handler]
    per_brand: int = 1
    total: int = 1


# --- handlers ----------------------------------------------------------------------------------


async def run_import(run: JobRun) -> Outcome:
    folder, brand = str(run.job.payload["folder"]), run.job.brand_id
    found = await asyncio.to_thread(importer.inspect, run.files, brand, folder)

    async def apply(db: AsyncSession) -> dict[str, Any]:
        pid, created = await importer.register(db, brand, folder, found, run.job.created_by)
        if created:
            audit.record(
                db,
                "studio.project_imported",
                ClientInfo(),
                actor_user_id=run.job.created_by,
                details={"brand": brand, "project": pid, "job": str(run.job.id)},
            )
        return {"project_id": pid, "created": created}

    return Outcome({}, apply)


LANES: tuple[Lane, ...] = (Lane("library", {"import": run_import}),)


# --- running ------------------------------------------------------------------------------------


class StudioWorker:
    def __init__(
        self,
        settings: Settings,
        studio: StudioSettings,
        maker: async_sessionmaker[AsyncSession],
        lanes: tuple[Lane, ...] = LANES,
    ) -> None:
        self.settings, self.studio, self.maker, self.lanes = settings, studio, maker, lanes
        self.files = StudioFiles(settings, studio)
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.stopping = asyncio.Event()
        self.paused = False
        self.running: dict[str, str] = {}

    async def run_once(self, lane: Lane) -> bool:
        """Run one job of the lane. False when nothing was due."""
        async with self.maker() as db, db.begin():
            job = await jobs.claim(
                db,
                list(lane.handlers),
                owner=self.worker_id,
                lease_s=LEASE_SECONDS,
                per_brand=lane.per_brand,
                total=lane.total,
            )
        if job is None:
            return False
        assert job.lease_token is not None
        run = JobRun(job, self.settings, self.studio, self.files, self.maker)
        self.running[lane.name] = str(job.id)
        beat = asyncio.create_task(self._beat(run, job.lease_token))
        try:
            await self._execute(run, job.lease_token, lane.handlers[job.kind])
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            self.running.pop(lane.name, None)
        return True

    async def _beat(self, run: JobRun, token: uuid.UUID) -> None:
        while True:
            await asyncio.sleep(BEAT_SECONDS)
            try:
                async with self.maker() as db, db.begin():
                    state = await jobs.heartbeat(
                        db, run.job.id, token, lease_s=LEASE_SECONDS, progress=run.progress
                    )
            except Exception as exc:  # a database hiccup; the lease outlives several beats
                log.warning("studio_heartbeat_failed", error=type(exc).__name__)
                continue
            if state == "cancel":
                run.cancel.set()
            elif state == "lost":
                run.lost.set()
                return

    async def _execute(self, run: JobRun, token: uuid.UUID, handler: Handler) -> None:
        job = run.job
        ctx = {"job": str(job.id), "kind": job.kind, "brand": job.brand_id}
        try:
            outcome = await handler(run)
            async with self.maker() as db, db.begin():
                result = (await outcome.apply(db) if outcome.apply else None) or outcome.result
                if not await jobs.finish(db, job.id, token, "succeeded", result=result):
                    await db.rollback()
                    log.warning("studio_job_lease_lost", **ctx)
                    return
            log.info("studio_job_succeeded", **ctx)
        except Cancelled:
            await self._end(job, token, "cancelled", "cancelled", "Cancelled.")
        except NeedsReview as exc:
            log.warning("studio_job_needs_review", code=exc.code, **ctx)
            await self._end(job, token, "needs_review", exc.code, exc.message)
        except RetryLater as exc:
            log.warning("studio_job_retry", code=exc.code, **ctx)
            await self._retry(job, exc.code, exc.message, exc.delay_s)
        except StudioError as exc:
            log.info("studio_job_failed", code=exc.code, **ctx)
            if exc.status >= 500:  # the disk or a tool is unavailable right now
                await self._retry(job, exc.code, exc.message, None)
            else:
                await self._end(job, token, "failed", exc.code, exc.message)
        except Exception as exc:
            # The traceback goes to the log under the job id; the person sees a safe message.
            log.exception("studio_job_error", error=type(exc).__name__, **ctx)
            message = f"Unexpected {type(exc).__name__}; see the log for job {job.id}."
            if job.on_lease_loss == "review":
                await self._end(job, token, "needs_review", "outcome_unknown", message)
            else:
                await self._retry(job, "internal_error", message, None)

    async def _end(
        self, job: StudioJob, token: uuid.UUID, status: str, code: str, message: str
    ) -> None:
        async with self.maker() as db, db.begin():
            await jobs.finish(db, job.id, token, status, error_code=code, error=message)

    async def _retry(self, job: StudioJob, code: str, message: str, delay: int | None) -> None:
        async with self.maker() as db, db.begin():
            await jobs.retry_later(db, job, code, message, delay_s=delay)

    async def serve_lane(self, lane: Lane) -> None:
        while not self.stopping.is_set():
            worked = False
            if not self.paused:
                try:
                    worked = await self.run_once(lane)
                except Exception as exc:  # e.g. the database restarts: this lane tries again
                    log.exception("studio_lane_error", lane=lane.name, error=type(exc).__name__)
            if not worked:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stopping.wait(), POLL_SECONDS)


async def main() -> int:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    check_data_root(settings)  # refuse to run without the HDD
    engine = build_engine(settings)
    maker = build_sessionmaker(engine)
    worker = StudioWorker(settings, studio_settings(), maker)
    worker.files.require_mount()

    def state() -> tuple[str, dict[str, Any]]:
        return "busy" if worker.running else "idle", {
            "jobs": dict(worker.running),
            "worker_id": worker.worker_id,
        }

    def on_paused(p: bool) -> None:
        worker.paused = p

    beat = Heartbeat(
        AgentRegistry(maker), STUDIO, settings.AGENT_HEARTBEAT_SECONDS, state, on_paused
    )
    beat.start()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stopping.set)
    log.info("studio_worker_started", worker_id=worker.worker_id)
    lanes = [asyncio.create_task(worker.serve_lane(lane)) for lane in worker.lanes]
    try:
        await worker.stopping.wait()
        # A job still running after this is taken over when its lease expires.
        await asyncio.wait(lanes, timeout=45)
    finally:
        for t in lanes:
            t.cancel()
        await asyncio.gather(*lanes, return_exceptions=True)
        await beat.stop()
        await engine.dispose()
        log.info("studio_worker_stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
