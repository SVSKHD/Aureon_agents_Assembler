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
from dataclasses import dataclass
from typing import Any

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.agents.registry import AgentRegistry, AgentSpec, Heartbeat
from app.core.config import Settings
from app.core.logging import configure_logging, get_logger
from app.core.procsec import make_non_dumpable
from app.db.session import build_engine, build_sessionmaker
from app.models.studio import PLATFORMS, StudioJob
from app.services import app_settings
from app.services.health import check_data_root
from app.studio import (
    backup,
    discovery,
    events,
    importer,
    jobs,
    library,
    motion,
    qa,
    rendering,
    renders,
    retention,
    speech,
    sync,
    watch,
)
from app.studio import engine as draw
from app.studio.creative import run_creative
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.images import run_image
from app.studio.media import MediaTools
from app.studio.overview import run_overview
from app.studio.publisher import run_publish
from app.studio.run import Cancelled, Handler, JobRun, NeedsReview, RetryLater
from app.studio.settings import StudioSettings, studio_settings
from app.studio.uploads import run_asset

log = get_logger("worker.studio")

STUDIO = AgentSpec("studio", "Spasta Studio worker", "media")
POLL_SECONDS = 3.0
# A lane that nobody called looks by itself this often. More would only be work for the database.
LOOK_SECONDS = 30.0
LEASE_SECONDS = 180
# Also the shortest time between two progress writes: the database is on a slow disk.
BEAT_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class Lane:
    name: str
    handlers: dict[str, Handler]
    per_brand: int = 1
    total: int = 1
    # Only posts to this platform.
    platform: str | None = None


# --- lanes -------------------------------------------------------------------------------------


LANES: tuple[Lane, ...] = (
    # Someone is looking at the screen and waits for these two: a new file, and its small editing
    # copy. A long scan, import or export must not stand in front of them. They share the
    # container's CPU and memory limits with everything else.
    Lane("ingest", {"asset": run_asset}),
    # Its small pictures and loudness for the timeline wait for the copy, not the reverse: jobs of
    # one brand run in the order they were asked for.
    Lane("preview", {"proxy": rendering.run_proxy, "overview": run_overview}),
    Lane(
        "library",
        {
            "import": importer.run_import,
            "retention": retention.run_retention,
            "recheck": retention.run_recheck,
            "library": library.run_library,
            "discover": discovery.run_discover,
            "sync": sync.run_sync,
        },
    ),
    # Slow and limited copies to another disk; nothing else waits for them.
    Lane("backup", {"backup": backup.run_backup}),
    # One encoder at a time for all brands together; they take turns.
    Lane(
        "media",
        {
            "render": rendering.run_render,
            "part": rendering.run_part,
            "version": rendering.run_version,
            "motion": motion.run_motion,
            "qa": qa.run_qa,
            "speech": speech.run_speech,
        },
    ),
    # One Claude job at a time, waited for here and run by the isolated runner.
    Lane("creative", {"creative": run_creative}),
    # Pictures by OpenAI: waiting for the network, no work for this server.
    Lane("image", {"image": run_image}, per_brand=1, total=3),
    # One slot per brand on every platform: a slow or hanging YouTube upload never holds up
    # Instagram or Threads, nor another brand, and the reverse.
    *(
        Lane(f"publish-{p}", {"publish": run_publish}, per_brand=1, total=4, platform=p)
        for p in PLATFORMS
    ),
)


# --- running ------------------------------------------------------------------------------------


class StudioWorker:
    def __init__(
        self,
        settings: Settings,
        studio: StudioSettings,
        maker: async_sessionmaker[AsyncSession],
        lanes: tuple[Lane, ...] = LANES,
        transport: httpx.AsyncBaseTransport | None = None,
        tools: MediaTools | None = None,
        redis: Redis | None = None,
    ) -> None:
        self.settings, self.studio, self.maker, self.lanes = settings, studio, maker, lanes
        self.files = StudioFiles(settings, studio)
        self.transport = transport
        self.tools = tools or MediaTools(settings)
        self.redis = redis
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.stopping = asyncio.Event()
        self.paused = False
        self.running: dict[str, str] = {}
        # Set when a job of this kind was queued, so that no lane waits for its next look.
        self.calls = {lane.name: asyncio.Event() for lane in lanes}

    def call(self, kind: str) -> None:
        for lane in self.lanes:
            if kind in lane.handlers:
                self.calls[lane.name].set()

    async def listen(self, engine: AsyncEngine) -> None:
        """Hear of new jobs from PostgreSQL. Without it every lane still looks regularly."""
        while not self.stopping.is_set():
            with contextlib.suppress(Exception):
                async with engine.connect() as conn:
                    raw: Any = (await conn.get_raw_connection()).driver_connection
                    await conn.commit()

                    def heard(_c: Any, _pid: int, _channel: str, kind: str) -> None:
                        self.call(kind)

                    await raw.add_listener(jobs.CHANNEL, heard)
                    try:
                        while not self.stopping.is_set() and not raw.is_closed():
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(self.stopping.wait(), 30)
                    finally:
                        if not raw.is_closed():
                            await raw.remove_listener(jobs.CHANNEL, heard)
            if not self.stopping.is_set():
                log.warning("studio_listener_lost")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stopping.wait(), 10)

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
                platform=lane.platform,
            )
        if job is None:
            return False
        assert job.lease_token is not None
        run = JobRun(
            job, self.settings, self.studio, self.files, self.maker, self.tools, self.transport
        )
        self.running[str(job.id)] = job.kind
        beats = [asyncio.create_task(self._beat(run, job.lease_token))]
        if self.redis is not None:
            beats.append(asyncio.create_task(events.tell(self.redis, run)))
        try:
            await self._execute(run, job.lease_token, lane.handlers[job.kind])
        finally:
            for beat in beats:
                beat.cancel()
            await asyncio.gather(*beats, return_exceptions=True)
            self.running.pop(str(job.id), None)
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
                run.stop.set()
            elif state == "lost":
                run.lost.set()
                run.stop.set()
                return

    async def _execute(self, run: JobRun, token: uuid.UUID, handler: Handler) -> None:
        job = run.job
        ctx = {"job": str(job.id), "kind": job.kind, "brand": job.brand_id}
        try:
            outcome = await handler(run)
            async with self.maker() as db, db.begin():
                result = (await outcome.apply(db) if outcome.apply else None) or outcome.result
                if not await jobs.finish(
                    db, job.id, token, outcome.status, result=result,
                    error_code=outcome.code, error=outcome.message,
                ):  # fmt: skip
                    await db.rollback()
                    log.warning("studio_job_lease_lost", **ctx)
                    return
            log.info("studio_job_ended", status=outcome.status, code=outcome.code, **ctx)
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
        call = self.calls[lane.name]
        while not self.stopping.is_set():
            worked = False
            call.clear()  # before looking: a job queued from here on is noticed
            if not self.paused:
                try:
                    worked = await self.run_once(lane)
                except Exception as exc:  # e.g. the database restarts: this lane tries again
                    log.exception("studio_lane_error", lane=lane.name, error=type(exc).__name__)
            if not worked:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(call.wait(), LOOK_SECONDS)

    async def watch_due(self) -> None:
        """One question for all lanes every few seconds: is work due that nobody announced (its time
        has come, or its worker is gone)?"""
        while not self.stopping.is_set():
            if not self.paused:
                try:
                    async with self.maker() as db:
                        for kind in await jobs.due(db):
                            self.call(kind)
                except Exception as exc:
                    log.warning("studio_due_check_failed", error=type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stopping.wait(), POLL_SECONDS)

    def stop(self) -> None:
        self.stopping.set()
        for call in self.calls.values():
            call.set()


async def main() -> int:
    settings = await app_settings.worker_settings()
    configure_logging(settings.LOG_LEVEL)
    # FFmpeg and Chromium read files from outside as our children: they cannot read our memory.
    if not make_non_dumpable():
        log.warning("studio_worker_dumpable")
    check_data_root(settings)  # refuse to run without the HDD
    engine = build_engine(settings)
    maker = build_sessionmaker(engine)
    # Only the live progress of running jobs goes through Redis; without it nothing else stops.
    redis = Redis.from_url(settings.REDIS_URL, socket_timeout=2, socket_connect_timeout=2)
    worker = StudioWorker(settings, studio_settings(), maker, redis=redis)
    worker.files.require_mount()
    by = await asyncio.to_thread(renders.maker, worker.files, worker.studio)
    here = by.engine or await asyncio.to_thread(motion.maker, worker.files, worker.studio)
    if here:
        await asyncio.to_thread(draw.announce, worker.files.root, here)
    if worker.studio.STUDIO_SPEECH_DIR:
        await asyncio.to_thread(speech.announce, worker.files.root, worker.studio)
    removed = await asyncio.to_thread(worker.files.clean_temp)
    if removed:
        log.info("studio_temp_cleaned", removed=removed)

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
        loop.add_signal_handler(sig, worker.stop)
    # The OpenAI key and prices come from Aureon's settings; a change restarts this worker.
    app_settings.start_worker_watch(
        settings, maker, worker.stopping, ("OPENAI_", "AI_MODEL_PRICES"), None
    )
    log.info("studio_worker_started", worker_id=worker.worker_id)
    # One loop per slot, so one brand's long upload leaves the others their own.
    lanes = [
        asyncio.create_task(worker.serve_lane(lane))
        for lane in worker.lanes
        for _ in range(lane.total)
    ]
    ear = asyncio.create_task(worker.listen(engine))
    due = asyncio.create_task(worker.watch_due())
    eye = asyncio.create_task(watch.Watcher(worker.studio, maker).run(worker.stopping))
    try:
        await worker.stopping.wait()
        # A job still running after this is taken over when its lease expires.
        await asyncio.wait(lanes, timeout=45)
    finally:
        for t in lanes:
            t.cancel()
        ear.cancel()
        eye.cancel()
        due.cancel()
        await asyncio.gather(*lanes, ear, eye, due, return_exceptions=True)
        await beat.stop()
        await redis.aclose()
        await engine.dispose()
        log.info("studio_worker_stopped")
    return 0


if __name__ == "__main__":
    app_settings.run_worker(main, "app.workers.studio")
