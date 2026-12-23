# ruff: noqa: F811  (the shared `gctx` fixture is imported, then requested by name)
"""Step leases, fencing and lease-expiry recovery in one process (graph_store claim / renew /
finish / recover / release). The real-process-kill version is tests/test_recovery_demo_d.py."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update

from app.models.orch import OrchStep
from app.models.plugins import PluginExecution
from app.orchestrator import graph_store
from app.orchestrator.graph_store import GraphClaim, GraphOutcome
from app.orchestrator.task_runner import run_graph_step
from tests.graph_kit import (
    GCtx,
    definition,
    drain,
    events,
    exec_output,
    gctx,  # noqa: F401  (fixture)
    publish,
    start,
    step,
    steps_by_key,
)

pytestmark = pytest.mark.db

ADD = "test.graph.add"
RETRY = {"max_attempts": 3, "backoff_seconds": 0}


async def _claim(ctx: GCtx, worker: str, limit: int = 4) -> list[GraphClaim]:
    async with ctx.maker() as db:
        claims = await graph_store.claim_ready_steps(
            db, worker_id=worker, settings=ctx.settings, limit=limit
        )
        await db.commit()
    return claims


async def _expire(ctx: GCtx, claim: GraphClaim) -> None:
    async with ctx.maker() as db:
        await db.execute(
            update(OrchStep)
            .where(OrchStep.id == claim.step_id)
            .values(locked_until=func.now() - timedelta(seconds=1))
        )
        await db.commit()


async def _recover(ctx: GCtx) -> int:
    async with ctx.maker() as db:
        n = await graph_store.recover_expired_steps(db, settings=ctx.settings)
        await db.commit()
    return n


async def _finish(ctx: GCtx, claim: GraphClaim, outcome: GraphOutcome) -> bool:
    async with ctx.maker() as db:
        ok = await graph_store.finish_graph_step(db, claim, outcome, settings=ctx.settings)
        await db.commit()
    return ok


async def _one(ctx: GCtx, wid: str, **step_kw: Any) -> tuple[Any, GraphClaim]:
    defn = definition(wid, [step("a", ADD, inputs={"x": 1}, retry=RETRY, **step_kw)])
    await publish(ctx, defn)
    task = await start(ctx, wid)
    (claim,) = await _claim(ctx, "w1")
    return task, claim


async def test_late_result_is_discarded_after_takeover(gctx: GCtx) -> None:
    task, old = await _one(gctx, "g.fence.late")
    assert old.fence == 1 and old.attempt == 1
    await _expire(gctx, old)
    assert await _recover(gctx) == 1  # no execution row: never started -> retry
    s = (await steps_by_key(gctx, task.id))["a"]
    assert s.status == "pending" and s.lease_owner is None
    async with gctx.maker() as db:
        await db.execute(update(OrchStep).where(OrchStep.id == s.id).values(next_attempt_at=None))
        await db.commit()
    (new,) = await _claim(gctx, "w2")
    assert new.fence == 2 and new.step_id == old.step_id

    # the old worker wakes up and reports: fenced out
    assert not await _finish(gctx, old, GraphOutcome(ok=True, output={"value": 99}))
    late = await events(gctx, task.id, "late_result_discarded")
    assert [(e.detail["fence"], e.detail["current_fence"]) for e in late] == [(1, 2)]
    async with gctx.maker() as db:
        assert await graph_store.save_checkpoint(db, old, {"x": 1}) is None
        r = await graph_store.renew_lease(db, old, settings=gctx.settings)
        assert not r.held
        r = await graph_store.renew_lease(db, new, settings=gctx.settings)
        assert r.held and not r.cancel_requested
        await db.commit()

    out = await run_graph_step(new, gctx.maker, gctx.settings)
    assert out.ok
    assert await _finish(gctx, new, out)
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"
    s = (await steps_by_key(gctx, task.id))["a"]
    assert (await exec_output(gctx, s))["value"] == 1  # the stale 99 never landed
    assert [e.event for e in await events(gctx, task.id, "lease_expired")] == ["lease_expired"]


async def test_finished_execution_survives_worker_loss(gctx: GCtx) -> None:
    """The worker ran the step to completion but died before recording it: recovery keeps the
    finished execution's result instead of running the plugin again."""
    task, claim = await _one(gctx, "g.fence.kept")
    out = await run_graph_step(claim, gctx.maker, gctx.settings)
    assert out.ok  # ... and the worker dies here, before finish_graph_step
    await _expire(gctx, claim)
    assert await _recover(gctx) == 1
    s = (await steps_by_key(gctx, task.id))["a"]
    assert s.status == "succeeded" and s.attempt == 1
    async with gctx.maker() as db:
        n = await db.scalar(
            select(func.count())
            .select_from(PluginExecution)
            .where(PluginExecution.run_id == task.id)
        )
    assert n == 1
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"


async def test_unstarted_non_idempotent_step_is_retried(gctx: GCtx) -> None:
    """No execution row = the plugin never started: safe to retry even when not idempotent."""
    defn = definition(
        "g.fence.nonidem", [step("a", "test.graph.nonidem_sleep", inputs={}, retry=RETRY)]
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    (claim,) = await _claim(gctx, "w1")
    await _expire(gctx, claim)
    await _recover(gctx)
    s = (await steps_by_key(gctx, task.id))["a"]
    assert s.status == "pending"
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"


async def test_checkpoints_are_fenced_and_counted(gctx: GCtx) -> None:
    task, claim = await _one(gctx, "g.fence.ckpt")
    async with gctx.maker() as db:
        assert await graph_store.save_checkpoint(db, claim, {"i": 1}) == 1
        assert await graph_store.save_checkpoint(db, claim, {"i": 2}) == 2
        with pytest.raises(ValueError):
            await graph_store.save_checkpoint(db, claim, {"big": "x" * 70_000})
        await db.commit()
    s = (await steps_by_key(gctx, task.id))["a"]
    assert s.checkpoint == {"i": 2} and s.checkpoint_seq == 2 and s.checkpoint_at is not None
    assert len(await events(gctx, task.id, "checkpoint_saved")) == 2
    await _expire(gctx, claim)
    await _recover(gctx)
    async with gctx.maker() as db:
        await db.execute(update(OrchStep).where(OrchStep.id == s.id).values(next_attempt_at=None))
        await db.commit()
    (again,) = await _claim(gctx, "w2")
    assert again.checkpoint == {"i": 2} and again.checkpoint_seq == 2  # handed to the retry


async def test_release_lease_gives_the_step_back(gctx: GCtx) -> None:
    task, claim = await _one(gctx, "g.fence.release")
    async with gctx.maker() as db:
        assert await graph_store.release_lease(db, claim, settings=gctx.settings)
        await db.commit()
    s = (await steps_by_key(gctx, task.id))["a"]
    assert s.status == "pending" and s.attempt == 0 and s.lease_owner is None
    (ev,) = await events(gctx, task.id, "lease_released")
    assert ev.detail["started"] is False and ev.detail["reason"] == "shutdown"
    assert not await _finish(gctx, claim, GraphOutcome(ok=True, output={}))
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"
    s = (await steps_by_key(gctx, task.id))["a"]
    assert s.fence == 2 and s.attempt == 1  # the released attempt is not counted
