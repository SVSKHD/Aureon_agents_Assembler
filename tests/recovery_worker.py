"""A real orchestrator worker process for the recovery tests (tests/test_recovery_demo_d.py).

Runs the production worker loop pieces (GraphPool, graph_pass with lease recovery, the
heartbeat, release on SIGTERM after the grace period) against the test database, with the
graph test plugins (tests/graph_kit.py) as its catalogue. Not a test module.

    python -m tests.recovery_worker --worker-id A --data-root /tmp/x [--lease 15]

TEST_DATABASE_URL names the database. The process prints `READY` once it polls.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path


async def _main(args: argparse.Namespace) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import Settings
    from app.plugins import catalogue
    from app.workers.orchestrator import GraphPool, _shutdown_grace
    from tests.graph_kit import ALL_SPECS

    url = os.environ["TEST_DATABASE_URL"]
    settings = Settings(
        ENV="test",
        DATABASE_URL=url,
        REDIS_URL=os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:1/15"),
        DATA_ROOT=Path(args.data_root),
        SECRET_KEY="t" * 40,
        CORS_ORIGINS="http://localhost:5173",
        GITHUB_TOKEN=None,
        DISCORD_WEBHOOK_URL=None,
        ANTHROPIC_API_KEY=None,
        IMAGE_PAUSE_WINDOWS=[],
    ).model_copy(
        update={
            "ORCH_TASK_WORKER_CONCURRENCY": 4,
            "ORCH_TASK_MAX_RUNNING_PER_USER": 4,
            "ORCH_GRAPH_MAX_PARALLEL": 4,
            "ORCH_STEP_LEASE_SECONDS": args.lease,
            "ORCH_STEP_HEARTBEAT_SECONDS": args.heartbeat,
            "ORCH_TASK_POLL_SECONDS": 0.25,
        }
    )
    catalogue.install(catalogue.Catalogue(ALL_SPECS))  # already registered by the test
    engine = create_async_engine(url, pool_size=8)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stopping.set)
    pool = GraphPool(maker, settings, args.worker_id)
    print("READY", flush=True)
    while not stopping.is_set():
        try:
            ran = await pool.fill()
        except Exception as exc:
            print(f"pass_failed {type(exc).__name__}: {exc}", flush=True)
            ran = 0
        if ran == 0:
            waiter = asyncio.create_task(stopping.wait())
            await asyncio.wait(
                {waiter, asyncio.create_task(pool.wait_any(0.25))},
                return_when=asyncio.FIRST_COMPLETED,
            )
            waiter.cancel()
    print(f"DRAINING {len(pool.inflight)}", flush=True)
    await pool.drain(_shutdown_grace(settings))
    await engine.dispose()
    print("STOPPED", flush=True)
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--worker-id", required=True)
    p.add_argument("--data-root", required=True)
    p.add_argument("--lease", type=int, default=15)
    p.add_argument("--heartbeat", type=int, default=2)
    args = p.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        return asyncio.run(_main(args))
    return 1


if __name__ == "__main__":
    sys.exit(main())
