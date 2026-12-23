"""Backtest durability across a real worker crash (Phase 1 stabilization, migration 0040).

A separate OS process claims a run and is killed with SIGKILL (no graceful release), then a
new worker recovers and completes it. Also: many concurrent claims never share a run."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import textwrap
import uuid

import pytest
from sqlalchemy import func, select

from app.models.trading import BacktestTrade
from app.services import research
from tests.test_backtest_leases_db import _get, _queue
from tests.test_research_db import Env, _load, aligned_now, env  # noqa: F401

pytestmark = pytest.mark.db

VICTIM = textwrap.dedent(
    """
    import asyncio, sys, types
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.services import research

    async def main():
        maker = async_sessionmaker(create_async_engine(sys.argv[1]), expire_on_commit=False)
        lease = types.SimpleNamespace(BACKTEST_LEASE_SECONDS=1)
        run_id = await research.claim_backtest(maker, worker_id="victim", settings=lease)
        print(run_id, flush=True)
        await asyncio.sleep(3600)  # "executing": killed before it finishes

    asyncio.run(main())
    """
)


async def test_concurrent_claims_never_share_a_run(env: Env) -> None:  # noqa: F811
    ids = set(await _queue(env, 20))
    got = await asyncio.gather(
        *(
            research.claim_backtest(env.maker, worker_id=f"w{i}", settings=env.settings)
            for i in range(40)
        )
    )
    claimed = [g for g in got if g is not None]
    assert len(claimed) == 20 and set(claimed) == ids  # each run exactly once


async def test_run_held_by_a_killed_process_is_recovered_and_completed(env: Env) -> None:  # noqa: F811
    await _load(env, [100 + (i % 20) - (i % 7) * 0.5 for i in range(300)], aligned_now())
    (a,) = await _queue(env)
    url = str(env.settings.DATABASE_URL.get_secret_value())
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", VICTIM, url, stdout=asyncio.subprocess.PIPE, cwd=os.getcwd()
    )
    try:
        assert proc.stdout is not None
        line = await asyncio.wait_for(proc.stdout.readline(), 60)
        assert uuid.UUID(line.decode().strip()) == a
        run = await _get(env, a)
        assert run.status == "running" and run.lease_owner == "victim" and run.attempts == 1
    finally:
        proc.send_signal(signal.SIGKILL)  # crash: no release, the lease just stops renewing
        await asyncio.wait_for(proc.wait(), 30)

    # Lease still valid right after the crash? It is 1 s long; wait it out.
    await asyncio.sleep(1.5)
    out = await research.recover_stale_backtests(env.maker, env.settings)
    assert out == {"requeued": 1, "failed": 0}
    run = await _get(env, a)
    assert run.status == "queued" and run.lease_owner is None
    assert run.error is not None and run.error.startswith(research.LEASE_EXPIRED)

    # A restarted worker picks it up and completes it exactly once.
    assert await research.claim_backtest(env.maker, worker_id="w-new", settings=env.settings) == a
    done = await research.run_backtest(env.maker, a, env.settings, worker_id="w-new")
    assert done["status"] == "done"
    run = await _get(env, a)
    assert run.status == "done" and run.attempts == 2 and run.lease_owner is None
    assert run.error is None
    async with env.maker() as db:
        n = await db.scalar(
            select(func.count())
            .select_from(BacktestTrade)
            .where(BacktestTrade.backtest_run_id == a)
        )
    assert n == done["trades"]
    # A second completion attempt by a stale holder writes nothing.
    again = await research.run_backtest(env.maker, a, env.settings, worker_id="victim")
    assert again == {"status": "lease_lost"}
