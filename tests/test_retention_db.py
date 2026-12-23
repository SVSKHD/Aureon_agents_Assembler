"""Execution-history retention (app/services/runtime_retention.py) against PostgreSQL 17:
the gate, the protection rules, batching and bounds, and that nothing outside its scope is
deleted (orch.side_effects, audit, approvals and ai.usage are never touched)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.ai import Usage
from app.models.auth import AuditEvent, User
from app.models.orch import OrchEvent, OrchSideEffect, OrchStep, OrchTask
from app.models.plugins import PluginExecution
from app.models.runtime import OrchControlRequest
from app.plugins import catalogue, registry
from app.services import runtime_retention as rr
from tests import test_plugins_kit as kit

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=400)  # older than both retentions (180 / 365 days)
MID = NOW - timedelta(days=200)  # executions expire, runs do not
NEW = NOW - timedelta(days=1)


@dataclass
class RCtx:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    user_id: uuid.UUID


@pytest.fixture
async def rctx(db_clean: str, settings: Settings) -> AsyncIterator[RCtx]:
    from app.auth.security import hash_password

    engine = create_async_engine(db_clean)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    catalogue.install(catalogue.Catalogue(kit.ALL))
    async with maker() as db:
        await registry.sync_catalogue(db, kit.ALL, actor="test")
        u = User(email="ret@test.local", password_hash=hash_password(kit.PASSWORD), role_id=2)
        db.add(u)
        await db.commit()
        uid = u.id
    s = settings.model_copy(
        update={
            "RETENTION_CLEANUP_ENABLED": True,
            "PLUGINS_EXECUTION_RETENTION_DAYS": 180,
            "ORCH_TASK_RETENTION_DAYS": 365,
        }
    )
    try:
        yield RCtx(maker, s, uid)
    finally:
        catalogue.install(None)
        await engine.dispose()


async def _run(ctx: RCtx, status: str, finished: datetime | None) -> uuid.UUID:
    async with ctx.maker() as db, db.begin():
        t = OrchTask(
            owner_user_id=ctx.user_id,
            created_by=ctx.user_id,
            title="r",
            status=status,
            trigger="now",
            idempotency_key=uuid.uuid4().hex,
            request_digest="0" * 64,
            created_at=(finished or NOW) - timedelta(minutes=5),
            finished_at=finished,
        )
        db.add(t)
        await db.flush()
        db.add(
            OrchStep(
                task_id=t.id,
                ordinal=1,
                name="s",
                agent_id="plugins",
                action="plugin:test.text.upper@1.0.0",
                idempotent=True,
                approval_required=False,
                timeout_seconds=30,
                status="succeeded" if status in rr.TERMINAL else "pending",
            )
        )
        db.add(OrchEvent(task_id=t.id, event="created", actor="test"))
        db.add(
            OrchControlRequest(
                user_id=ctx.user_id,
                idempotency_key=uuid.uuid4().hex,
                task_id=t.id,
                action="pause",
                request_digest="1" * 64,
            )
        )
        return t.id


async def _exec(
    ctx: RCtx, run_id: uuid.UUID | None, finished: datetime | None, status: str = "succeeded"
) -> uuid.UUID:
    eid = uuid.uuid4()
    async with ctx.maker() as db, db.begin():
        db.add(
            PluginExecution(
                id=eid,
                correlation_id=uuid.uuid4(),
                run_id=run_id,
                plugin_id="test.text.upper",
                plugin_version="1.0.0",
                user_id=ctx.user_id,
                idempotency_key=f"k-{eid}",
                input_digest="0" * 64,
                status=status,
                started_at=(finished or NOW) - timedelta(seconds=1),
                finished_at=finished,
            )
        )
    return eid


async def _ledger(
    ctx: RCtx, status: str, *, task_id: uuid.UUID | None, execution_id: uuid.UUID | None
) -> None:
    async with ctx.maker() as db, db.begin():
        db.add(
            OrchSideEffect(
                idempotency_key=uuid.uuid4().hex,
                task_id=task_id,
                execution_id=execution_id,
                kind="internal_write",
                status=status,
            )
        )


async def _exists(ctx: RCtx, model: Any, pk: Any) -> bool:
    async with ctx.maker() as db:
        return await db.get(model, pk, populate_existing=True) is not None


async def _count(ctx: RCtx, model: Any) -> int:
    async with ctx.maker() as db:
        return int(await db.scalar(select(func.count()).select_from(model)) or 0)


async def test_gate_off_deletes_nothing(rctx: RCtx) -> None:
    rid = await _run(rctx, "succeeded", OLD)
    eid = await _exec(rctx, rid, OLD)
    off = rctx.settings.model_copy(update={"RETENTION_CLEANUP_ENABLED": False})
    res = await rr.purge_history(rctx.maker, off, now=NOW)
    assert res.enabled is False and res.executions_deleted == res.runs_deleted == 0
    assert await _exists(rctx, OrchTask, rid) and await _exists(rctx, PluginExecution, eid)


async def test_scheduler_registers_the_job_only_when_enabled(rctx: RCtx) -> None:
    from app.workers import scheduler

    assert scheduler.TASKS["runtime_retention"] is scheduler.runtime_retention
    off = rctx.settings.model_copy(update={"RETENTION_CLEANUP_ENABLED": False})
    assert "runtime-retention" not in {j[0] for j in scheduler.default_jobs(off)}
    on = {j[0]: j for j in scheduler.default_jobs(rctx.settings)}
    assert on["runtime-retention"][1:] == ("runtime_retention", scheduler.RUNTIME_RETENTION_CRON)
    # the task itself is a no-op while the flag is off
    ctx = scheduler.TaskContext(off, rctx.maker, None)
    assert (await scheduler.runtime_retention(ctx))["enabled"] is False


async def test_protection_rules(rctx: RCtx) -> None:
    # deletable: an old finished run whose executions are old too, a standalone old execution
    gone_run = await _run(rctx, "succeeded", OLD)
    gone_exec = await _exec(rctx, gone_run, OLD)
    lone_exec = await _exec(rctx, None, OLD, status="failed")
    # kept: recent rows
    new_run = await _run(rctx, "succeeded", NEW)
    new_exec = await _exec(rctx, new_run, NEW)
    # kept: a run older than the run retention whose execution is not yet expired
    mid_run = await _run(rctx, "failed", OLD)
    mid_exec = await _exec(rctx, mid_run, NEW)
    # kept: anything of a non-terminal run, however old
    live_run = await _run(rctx, "running", None)
    live_old_exec = await _exec(rctx, live_run, OLD)
    queued_run = await _run(rctx, "queued", None)
    # kept: a still-running execution
    running_exec = await _exec(rctx, None, None, status="running")
    # kept: execution and run referenced by an open (pending / uncertain) ledger row
    led_run = await _run(rctx, "failed", OLD)
    led_exec = await _exec(rctx, led_run, OLD)
    await _ledger(rctx, "uncertain", task_id=led_run, execution_id=led_exec)
    pend_exec = await _exec(rctx, None, OLD)
    await _ledger(rctx, "pending", task_id=None, execution_id=pend_exec)
    # kept: an old finished run with a committed ledger row (the ledger keeps its task id);
    # its old execution goes
    com_run = await _run(rctx, "succeeded", OLD)
    com_exec = await _exec(rctx, com_run, OLD)
    await _ledger(rctx, "committed", task_id=com_run, execution_id=com_exec)
    # out of scope, never touched
    async with rctx.maker() as db, db.begin():
        db.add(Usage(agent="t", budget="business", model="m", outcome="ok", run_id=gone_run,
                     execution_id=gone_exec, at=OLD))  # fmt: skip
        db.add(AuditEvent(event_type="t", details={}, occurred_at=OLD))
    ledger_before = await _count(rctx, OrchSideEffect)

    res = await rr.purge_history(rctx.maker, rctx.settings, now=NOW)
    assert res.enabled is True

    for eid in (gone_exec, lone_exec, com_exec):
        assert not await _exists(rctx, PluginExecution, eid)
    assert not await _exists(rctx, OrchTask, gone_run)
    for eid in (new_exec, mid_exec, live_old_exec, running_exec, led_exec, pend_exec):
        assert await _exists(rctx, PluginExecution, eid), eid
    for rid in (new_run, mid_run, live_run, queued_run, led_run, com_run):
        assert await _exists(rctx, OrchTask, rid), rid
    assert (res.executions_deleted, res.runs_deleted) == (3, 1)

    # the run went with its steps, events and control requests (FK cascade) only
    async with rctx.maker() as db:
        for model in (OrchStep, OrchEvent, OrchControlRequest):
            assert not await db.scalar(
                select(func.count()).select_from(model).where(model.task_id == gone_run)
            )
        kept_steps = await db.scalar(select(func.count()).select_from(OrchStep))
    assert kept_steps == 6
    assert await _count(rctx, OrchSideEffect) == ledger_before
    assert await _count(rctx, Usage) == 1 and await _count(rctx, AuditEvent) >= 1
    async with rctx.maker() as db:
        row = await db.scalar(select(OrchSideEffect).where(OrchSideEffect.task_id == com_run))
    assert row is not None  # the ledger still points at its (kept) run

    # a second pass finds nothing more
    again = await rr.purge_history(rctx.maker, rctx.settings, now=NOW)
    assert (again.executions_deleted, again.runs_deleted) == (0, 0)


async def test_batches_are_bounded_and_resume(rctx: RCtx) -> None:
    runs = [await _run(rctx, "succeeded", OLD) for _ in range(5)]
    for rid in runs:
        await _exec(rctx, rid, OLD)
        await _exec(rctx, rid, OLD)
    # 10 executions, batches of 3, at most 2 batches per pass
    first = await rr.purge_history(rctx.maker, rctx.settings, now=NOW, batch_size=3,
                                   max_batches=2)  # fmt: skip
    assert first.executions_deleted == 6 and first.execution_batches == 2
    assert first.more_pending is True and first.runs_deleted <= 3
    assert await _count(rctx, PluginExecution) == 4
    second = await rr.purge_history(rctx.maker, rctx.settings, now=NOW, batch_size=3,
                                    max_batches=2)  # fmt: skip
    assert second.executions_deleted == 4
    third = await rr.purge_history(rctx.maker, rctx.settings, now=NOW, batch_size=3,
                                   max_batches=5)  # fmt: skip
    assert await _count(rctx, PluginExecution) == 0
    assert await _count(rctx, OrchTask) == 0
    assert first.runs_deleted + second.runs_deleted + third.runs_deleted == 5
    assert third.more_pending is False
