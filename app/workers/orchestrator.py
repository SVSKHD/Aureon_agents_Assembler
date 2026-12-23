"""Task worker: runs persistent orchestration tasks (docs/45).

    python -m app.workers.orchestrator

Each pass does three things, in separate transactions:

1. recover: tasks whose worker died mid-step lose their lease and are retried or failed,
2. claim: due, unpaused tasks are leased (up to ORCH_TASK_WORKER_CONCURRENCY, at most
   ORCH_TASK_MAX_RUNNING_PER_USER per owner), and their next step is prepared; a step that
   needs approval files its request instead of running,
3. run: each claimed step is called through its agent with its own timeout, then the result
   is written back with the lease still checked.

Phase 3: the same worker also runs graph runs (`engine='graph'`, app/orchestrator/graph_store.py):
each pass recovers expired step leases, then claims ready steps (bounded by each run's
max_parallel, ORCH_GRAPH_MAX_PARALLEL, the per-user cap and this worker's capacity) and runs
them concurrently, each with a heartbeat that renews its step lease and watches for
cancellation. In `main()` graph steps run in a pool, so a long step never blocks other claims.
SIGTERM stops claiming, lets running steps finish for ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS
(Settings, default 20), then cancels the rest and releases their leases (`lease_released`).

The worker holds no secrets of its own. Freefall calls use a token minted per call for the
task's owner (docs/43). Without FREEFALL_BASE_URL and a signing key, Freefall steps fail with
`not_configured` and nothing is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
from dataclasses import replace
from datetime import UTC, datetime

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.heartbeat import touch_heartbeat_file
from app.core.logging import configure_logging, get_logger
from app.db.session import build_engine, build_sessionmaker
from app.orchestrator import graph_store, policy_hooks, task_store
from app.orchestrator.freefall.client import FreefallClient, identity_minter
from app.orchestrator.identity import Identity, build_identity
from app.orchestrator.task_runner import run_action, run_graph_step
from app.plugins import catalogue as plugin_catalogue
from app.plugins import registry as plugin_registry
from app.plugins.registry import RunningAction
from app.services import app_settings
from app.services.approvals import ApprovalGate

log = get_logger("worker.orchestrator")


def _worker_id() -> str:
    return f"{socket.gethostname()[:32]}:{os.getpid()}"[:64]


def _shutdown_grace(settings: Settings) -> float:
    """Seconds running graph steps get to finish on SIGTERM (Settings, default 20, 0..600)."""
    return float(settings.ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS)


async def run_graph_claim(
    sm: async_sessionmaker[AsyncSession],
    settings: Settings,
    claim: graph_store.GraphClaim,
    *,
    cancel: asyncio.Event | None = None,
) -> bool:
    """Run one claimed graph step with its heartbeat, then record the result (fenced).
    Returns whether the result was accepted. `cancel` lets the owner (shutdown) stop it."""
    cancelled = cancel or asyncio.Event()
    lost = False
    revocation: RunningAction = "none"

    async def heartbeat() -> None:
        nonlocal lost, revocation
        poll = max(0.5, min(2.0, float(settings.ORCH_STEP_HEARTBEAT_SECONDS)))
        loop = asyncio.get_running_loop()
        next_renew = loop.time() + settings.ORCH_STEP_HEARTBEAT_SECONDS
        while not cancelled.is_set():
            await asyncio.sleep(poll)
            try:
                async with sm() as db:
                    if loop.time() >= next_renew:
                        r = await graph_store.renew_lease(db, claim, settings=settings)
                        await db.commit()
                        next_renew = loop.time() + settings.ORCH_STEP_HEARTBEAT_SECONDS
                        if not r.held:
                            lost = True
                            log.warning("orch_step_lease_lost", step_id=str(claim.step_id))
                            cancelled.set()
                            return
                        if r.cancel_requested:
                            cancelled.set()
                            return
                        # Revocation (registry.RevocationStatus): a security revocation of a
                        # sandbox execution is cancelled now (Hooks.cancelled kills the
                        # container); anything else finishes and is flagged.
                        action = await policy_hooks.heartbeat_action(db, claim)
                        if action == "cancel_at_heartbeat":
                            revocation = action
                            log.warning("orch_step_revoked", step_id=str(claim.step_id))
                            cancelled.set()
                            return
                        if action == "finish_flagged":
                            revocation = action
                    elif await graph_store.cancel_requested(db, claim.task_id):
                        cancelled.set()
                        return
            except Exception as exc:  # a failed heartbeat is retried; the lease covers gaps
                log.warning("orch_heartbeat_failed", error=type(exc).__name__)

    hb = asyncio.create_task(heartbeat())
    try:
        outcome = await run_graph_step(claim, sm, settings, cancelled=cancelled)
    finally:
        hb.cancel()
        with contextlib.suppress(BaseException):
            await hb
    if revocation == "none":
        # Revoked after the last heartbeat but before the step finished: it ran to the end.
        async with sm() as db:
            if await policy_hooks.heartbeat_action(db, claim) != "none":
                revocation = "finish_flagged"
    if revocation == "cancel_at_heartbeat":
        outcome = replace(
            outcome, ok=False, output=None, cancelled=False, error_code="plugin_revoked"
        )
    elif revocation == "finish_flagged":
        async with sm() as db:
            await policy_hooks.flag_revoked(db, outcome.execution_id)
            await db.commit()
    if (
        revocation != "cancel_at_heartbeat"
        and cancel is not None
        and cancel.is_set()
        and not lost
        and not outcome.ok
    ):
        # Shutdown: give the step back instead of counting the abandoned attempt.
        async with sm() as db:
            await graph_store.release_lease(db, claim, settings=settings)
            await db.commit()
        return False
    async with sm() as db:
        accepted = await graph_store.finish_graph_step(db, claim, outcome, settings=settings)
        await db.commit()
    log.info(
        "orch_graph_step_finished",
        task_id=str(claim.task_id),
        step=claim.step_key,
        fence=claim.fence,
        ok=outcome.ok,
        code=outcome.error_code,
        accepted=accepted,
    )
    return accepted


async def graph_pass(
    sm: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    worker_id: str,
    limit: int,
    now: datetime | None = None,
) -> list[graph_store.GraphClaim]:
    """Recover expired step leases, then claim up to `limit` ready graph steps."""
    async with sm() as db:
        recovered = await graph_store.recover_expired_steps(db, settings=settings, now=now)
        await db.commit()
    if recovered:
        log.warning("orch_step_leases_recovered", count=recovered)
    async with sm() as db:
        claims = await graph_store.claim_ready_steps(
            db, worker_id=worker_id, settings=settings, limit=limit, now=now
        )
        await db.commit()
    return claims


async def run_once(
    sm: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    worker_id: str,
    freefall: FreefallClient | None,
    now: datetime | None = None,
) -> int:
    """One pass: the sequential engine (unchanged), then one graph pass whose claimed steps
    run concurrently and are awaited. Returns the number of claims it ran."""
    ran = await legacy_pass(sm, settings, worker_id=worker_id, freefall=freefall, now=now)
    claims = await graph_pass(
        sm, settings, worker_id=worker_id, limit=settings.ORCH_TASK_WORKER_CONCURRENCY, now=now
    )
    await asyncio.gather(*(run_graph_claim(sm, settings, c) for c in claims))
    return ran + len(claims)


class GraphPool:
    """Graph steps in flight in this worker (main loop): claims fill free slots, each step
    runs as its own asyncio task with its heartbeat."""

    def __init__(
        self, sm: async_sessionmaker[AsyncSession], settings: Settings, worker_id: str
    ) -> None:
        self.sm = sm
        self.settings = settings
        self.worker_id = worker_id
        self.capacity = settings.ORCH_TASK_WORKER_CONCURRENCY
        self.inflight: dict[asyncio.Task[bool], asyncio.Event] = {}

    async def fill(self) -> int:
        free = self.capacity - len(self.inflight)
        claims = await graph_pass(self.sm, self.settings, worker_id=self.worker_id, limit=free)
        for c in claims:
            stop = asyncio.Event()
            t = asyncio.create_task(run_graph_claim(self.sm, self.settings, c, cancel=stop))
            self.inflight[t] = stop
            t.add_done_callback(lambda done: self.inflight.pop(done, None))  # type: ignore[arg-type]
        return len(claims)

    async def wait_any(self, seconds: float) -> None:
        if not self.inflight:
            await asyncio.sleep(seconds)
            return
        await asyncio.wait(set(self.inflight), timeout=seconds, return_when=asyncio.FIRST_COMPLETED)

    async def drain(self, grace: float) -> None:
        """Shutdown: running steps get `grace` seconds to finish; then they are cancelled
        and their leases released."""
        if not self.inflight:
            return
        tasks = set(self.inflight)
        _, pending = await asyncio.wait(tasks, timeout=grace)
        for t in pending:
            ev = self.inflight.get(t)
            if ev is not None:
                ev.set()
        if pending:
            await asyncio.wait(pending, timeout=30)


async def legacy_pass(
    sm: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    worker_id: str,
    freefall: FreefallClient | None,
    now: datetime | None = None,
) -> int:
    """The Phase 1/2 sequential pass, unchanged. Returns the number of claims it ran."""
    now = now or datetime.now(UTC)
    task_store.register_task_approvals()  # idempotent; approvals need the kind registered
    plugin_registry.register_plugin_approvals()  # Phase 3 plugin.version kind (idempotent)
    gate = ApprovalGate(sm, settings)

    async with sm() as db:
        recovered = await task_store.recover_expired(db, settings=settings, now=now)
        await db.commit()
    if recovered:
        log.warning("orch_leases_recovered", count=recovered)

    async with sm() as db:
        claims = await task_store.claim_due(
            db, worker_id=worker_id, settings=settings, gate=gate, now=now
        )
        await db.commit()

    sem = asyncio.Semaphore(settings.ORCH_TASK_WORKER_CONCURRENCY)

    async def _one(claim: task_store.Claim) -> None:
        async with sem:
            outcome = await run_action(claim, freefall=freefall, sm=sm, settings=settings)
        async with sm() as db:
            await task_store.finish_step(db, claim, outcome, settings=settings, now=now)
            await db.commit()
        log.info(
            "orch_step_finished",
            task_id=str(claim.task_id),
            step=claim.ordinal,
            action=claim.action,
            ok=outcome.ok,
            code=outcome.error_code,
        )

    await asyncio.gather(*(_one(c) for c in claims))
    return len(claims)


def _freefall_client(
    settings: Settings, http: httpx.AsyncClient, identity: Identity | None
) -> FreefallClient | None:
    if not settings.FREEFALL_BASE_URL or identity is None:
        return None
    return FreefallClient(
        http,
        settings.FREEFALL_BASE_URL,
        identity_minter(identity),
        timeout_seconds=settings.FREEFALL_TIMEOUT_SECONDS,
    )


async def main() -> int:
    settings = await app_settings.worker_settings()
    configure_logging(settings.LOG_LEVEL)
    engine = build_engine(settings)
    maker = build_sessionmaker(engine)
    redis = Redis.from_url(settings.REDIS_URL)
    identity = build_identity(settings, redis)

    task_store.register_task_approvals()
    plugin_registry.register_plugin_approvals()
    # Phase 2: the built-in plugin catalogue is registered before the first pass (idempotent;
    # never fatal: an outage or a version conflict leaves those plugins unexecutable).
    await plugin_catalogue.sync_at_startup(maker, settings, where="orchestrator-worker")
    worker_id = _worker_id()
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stopping.set)

    log.info("orch_worker_started", worker_id=worker_id, freefall=bool(settings.FREEFALL_BASE_URL))
    pool = GraphPool(maker, settings, worker_id)
    async with httpx.AsyncClient() as http:
        freefall = _freefall_client(settings, http, identity)
        while not stopping.is_set():
            try:
                ran = await legacy_pass(maker, settings, worker_id=worker_id, freefall=freefall)
                ran += await pool.fill()
                # Container liveness (compose `orchestrator-worker`, app/workers/healthcheck):
                # only a pass that reached the database counts, so a worker that can no longer
                # recover or claim turns unhealthy instead of looking alive.
                await asyncio.to_thread(touch_heartbeat_file)
            except Exception as exc:
                # Log the class only: messages can carry connection details.
                log.error("orch_pass_failed", error=type(exc).__name__)
                ran = 0
            if ran == 0:
                waiter = asyncio.create_task(stopping.wait())
                await asyncio.wait(
                    {waiter, asyncio.create_task(pool.wait_any(settings.ORCH_TASK_POLL_SECONDS))},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                waiter.cancel()
        log.info("orch_worker_draining", worker_id=worker_id, inflight=len(pool.inflight))
        await pool.drain(_shutdown_grace(settings))
    await engine.dispose()
    await redis.aclose()
    log.info("orch_worker_stopped", worker_id=worker_id)
    return 0


if __name__ == "__main__":
    app_settings.run_worker(main, "app.workers.orchestrator")
