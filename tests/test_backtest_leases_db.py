"""Durable backtest claims (migration 0040, Phase 1 stabilization): leases, renewal, the
stale-run sweep, lease-checked results and graceful release."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from app.core.config import Settings
from app.models.trading import BacktestRun, BacktestTrade
from app.services import research
from app.workers.research import BACKTEST, ResearchWorker
from tests.test_research_db import STEP, Env, _load, aligned_now, env  # noqa: F401

pytestmark = pytest.mark.db


async def _queue(e: Env, n: int = 1) -> list[uuid.UUID]:
    end = aligned_now()
    ids = []
    async with e.maker() as db, db.begin():
        for _ in range(n):
            run = BacktestRun(
                strategy_version_id=e.version.id,
                instrument_id=e.inst.id,
                timeframe="5m",
                period_start=end - STEP * 400,
                period_end=end,
                params={"fast": 3, "slow": 8},
            )
            db.add(run)
            await db.flush()
            ids.append(run.id)
    return ids


async def _get(e: Env, run_id: uuid.UUID) -> BacktestRun:
    async with e.maker() as db:
        run = await db.get(BacktestRun, run_id)
        assert run is not None
        return run


async def _expire(e: Env, run_id: uuid.UUID) -> None:
    async with e.maker() as db, db.begin():
        await db.execute(
            update(BacktestRun)
            .where(BacktestRun.id == run_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def test_claim_takes_a_lease_and_counts_the_attempt(env: Env) -> None:  # noqa: F811
    a, b = await _queue(env, 2)
    got = {
        await research.claim_backtest(env.maker, worker_id="w1", settings=env.settings),
        await research.claim_backtest(env.maker, worker_id="w2", settings=env.settings),
    }
    assert got == {a, b}  # two claims, two different runs
    assert await research.claim_backtest(env.maker, worker_id="w3") is None
    run = await _get(env, a)
    assert run.status == "running" and run.attempts == 1 and run.lease_owner in ("w1", "w2")
    assert run.lease_expires_at is not None and run.heartbeat_at is not None
    left = run.lease_expires_at - datetime.now(UTC)
    assert timedelta(seconds=env.settings.BACKTEST_LEASE_SECONDS - 30) < left


async def test_renew_extends_only_our_leases(env: Env) -> None:  # noqa: F811
    (a,) = await _queue(env)
    assert await research.claim_backtest(env.maker, worker_id="w1", settings=env.settings) == a
    later = datetime.now(UTC) + timedelta(hours=1)
    assert (
        await research.renew_backtest_leases(env.maker, [a], worker_id="other", now=later) == set()
    )
    assert await research.renew_backtest_leases(
        env.maker, [a], worker_id="w1", settings=env.settings, now=later
    ) == {a}
    run = await _get(env, a)
    assert run.lease_expires_at is not None and run.lease_expires_at > later


async def test_sweep_requeues_then_fails_with_lease_expired(env: Env) -> None:  # noqa: F811
    s = Settings.model_validate({**env.settings.model_dump(), "BACKTEST_MAX_ATTEMPTS": 2})
    a, fresh = await _queue(env, 2)
    assert await research.claim_backtest(env.maker, worker_id="w1", settings=s) == a
    assert await research.claim_backtest(env.maker, worker_id="w1", settings=s) == fresh
    await _expire(env, a)
    # Attempt 1 of 2 expired: back to the queue; the live lease is untouched.
    assert await research.recover_stale_backtests(env.maker, s) == {"requeued": 1, "failed": 0}
    run = await _get(env, a)
    assert run.status == "queued" and run.lease_owner is None and run.started_at is None
    assert run.error and run.error.startswith("lease_expired")
    assert (await _get(env, fresh)).status == "running"
    # Attempt 2 of 2 expires too: failed, with the reason.
    assert await research.claim_backtest(env.maker, worker_id="w2", settings=s) == a
    await _expire(env, a)
    assert await research.recover_stale_backtests(env.maker, s) == {"requeued": 0, "failed": 1}
    run = await _get(env, a)
    assert run.status == "failed" and run.attempts == 2 and run.finished_at is not None
    assert run.error and run.error.startswith("lease_expired") and "w2" in run.error


async def test_sweep_takes_back_runs_claimed_before_0040(env: Env) -> None:  # noqa: F811
    old, recent = await _queue(env, 2)
    async with env.maker() as db, db.begin():  # what the old worker left: running, no lease
        for rid, age in ((old, 3600), (recent, 5)):
            await db.execute(
                update(BacktestRun)
                .where(BacktestRun.id == rid)
                .values(status="running", started_at=datetime.now(UTC) - timedelta(seconds=age))
            )
    assert await research.recover_stale_backtests(env.maker, env.settings) == {
        "requeued": 1,
        "failed": 0,
    }
    assert (await _get(env, old)).status == "queued"
    assert (await _get(env, recent)).status == "running"  # may still be running somewhere


async def test_a_run_taken_back_is_not_written_over(env: Env) -> None:  # noqa: F811
    await _load(env, [100 + (i % 20) - (i % 7) * 0.5 for i in range(300)], aligned_now())
    (a,) = await _queue(env)
    assert await research.claim_backtest(env.maker, worker_id="w1", settings=env.settings) == a
    await _expire(env, a)
    await research.recover_stale_backtests(env.maker, env.settings)  # requeued
    out = await research.run_backtest(env.maker, a, env.settings, worker_id="w1")
    assert out == {"status": "lease_lost"}
    run = await _get(env, a)
    assert run.status == "queued" and run.metrics == {}
    async with env.maker() as db:
        n = await db.scalar(
            select(func.count())
            .select_from(BacktestTrade)
            .where(BacktestTrade.backtest_run_id == a)
        )
    assert n == 0
    # Claimed again, it completes and clears the lease.
    assert await research.claim_backtest(env.maker, worker_id="w2", settings=env.settings) == a
    out = await research.run_backtest(env.maker, a, env.settings, worker_id="w2")
    assert out["status"] == "done"
    run = await _get(env, a)
    assert run.status == "done" and run.attempts == 2 and run.lease_owner is None
    assert run.error is None


async def test_release_on_graceful_stop_does_not_spend_an_attempt(env: Env) -> None:  # noqa: F811
    (a,) = await _queue(env)
    assert await research.claim_backtest(env.maker, worker_id="w1", settings=env.settings) == a
    assert await research.release_backtests(env.maker, [a], worker_id="other") == 0
    assert await research.release_backtests(env.maker, [a], worker_id="w1") == 1
    run = await _get(env, a)
    assert run.status == "queued" and run.attempts == 0 and run.lease_owner is None


async def test_worker_sweeps_on_start_and_counts_in_its_heartbeat(env: Env) -> None:  # noqa: F811
    (a,) = await _queue(env)
    assert await research.claim_backtest(env.maker, worker_id="dead", settings=env.settings) == a
    await _expire(env, a)
    worker = ResearchWorker(env.settings, env.maker, {})
    await worker.backtest_maintenance()
    assert (await _get(env, a)).status == "queued"
    _, details = worker.lane(BACKTEST).state()
    assert details["recovered_requeued"] == 1
    # The worker's own claim is renewed; one taken from it is dropped from what it holds.
    b = await research.claim_backtest(env.maker, worker_id=worker.worker_id, settings=env.settings)
    assert b == a
    worker.held_backtests.add(a)
    await worker.backtest_maintenance()
    assert worker.held_backtests == {a}
    async with env.maker() as db, db.begin():
        await db.execute(update(BacktestRun).where(BacktestRun.id == a).values(lease_owner="x"))
    await worker.backtest_maintenance()
    assert worker.held_backtests == set()
