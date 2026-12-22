# ruff: noqa: F811  (the shared `pctx` fixture is imported, then requested by name)
"""Regression tests for the Phase 2 runtime review findings (DB): executions never stay
`running` when the finish fails, a late finish never overwrites recovery's verdict, stored
error messages are redacted, discovery reuse is scoped to the caller, metrics read AI
attribution from ai.usage, concurrent workflow starts with one Idempotency-Key, purge as the
app role."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.models.plugins import PluginExecution
from app.orchestrator import task_store
from app.orchestrator.scopes import scopes_for_role
from app.orchestrator.task_runner import run_plugin_step
from app.plugins import catalogue, executor, registry
from app.plugins.contract import ErrorClass, ExecutionRequest, PermissionContext, PluginError
from tests import test_plugins_kit as kit
from tests.test_plugins_kit import Ctx, pctx  # noqa: F401  (fixture)
from tests.test_plugins_orch_db import DEMO, _claim_without_running, _publish, _start

pytestmark = pytest.mark.db


def _req(ctx: Ctx, ref: str, **kw: Any) -> ExecutionRequest:
    pid, ver = ref.split("@")
    return ExecutionRequest(
        correlation_id=uuid.uuid4(),
        plugin_id=pid,
        plugin_version=ver,
        permission=PermissionContext(user_id=ctx.user_id, scopes=scopes_for_role("user")),
        idempotency_key=f"k-{uuid.uuid4()}",
        **kw,
    )


async def _row(ctx: Ctx, eid: uuid.UUID) -> PluginExecution:
    async with ctx.maker() as db:
        row = await db.get(PluginExecution, eid)
        assert row is not None
        return row


# --- 1. finish failures never leave `running` -------------------------------------------------


async def test_nul_in_output_is_a_final_unstorable_output_failure(pctx: Ctx) -> None:
    spec = next(s for s in catalogue.load_builtin_catalogue() if s.plugin_id == "data.json.parse")
    catalogue.install(catalogue.Catalogue([*kit.ALL, spec]))
    async with pctx.maker() as db:
        await registry.sync_catalogue(db, [spec], actor="t")
        await db.commit()
    req = _req(pctx, spec.ref, inputs={"text": '[{"a":"x\\u0000y"}]'})
    res = await executor.execute(pctx.maker, req, settings=pctx.settings)
    assert res.status == "failed" and res.error_class is ErrorClass.invalid_output
    assert res.error_code == "unstorable_output" and res.retry_eligible is False
    row = await _row(pctx, req.execution_id)
    assert row.status == "failed" and row.finished_at is not None and row.output is None


async def test_nul_in_inputs_is_stored_scrubbed(pctx: Ctx) -> None:
    req = _req(pctx, "test.text.upper@1.0.0", inputs={"text": "a\x00b"})
    res = await executor.execute(pctx.maker, req, settings=pctx.settings)
    # The handler's output carries the NUL too: refused at finish, never stuck.
    assert res.status == "failed" and res.error_code == "unstorable_output"
    row = await _row(pctx, req.execution_id)
    assert row.input_preview == {"text": "a\ufffdb"}


async def test_finish_transaction_failure_closes_the_row(
    pctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(db: Any, execution_id: uuid.UUID) -> list[int]:
        raise RuntimeError("database said something with data in it")

    monkeypatch.setattr(executor, "ai_usage_ids_for_execution", boom)
    finished: list[str] = []

    async def on_finished(db: Any, row: PluginExecution) -> None:
        finished.append(row.status)

    req = _req(pctx, "test.text.upper@1.0.0", inputs={"text": "hi"})
    res = await executor.execute(
        pctx.maker, req, settings=pctx.settings, hooks=executor.Hooks(finished=on_finished)
    )
    assert res.status == "failed" and res.error_class is ErrorClass.internal_error
    assert res.error_code == "finish_failed"
    assert res.retry_eligible is (kit.UPPER.retry_eligible and kit.UPPER.idempotent)
    row = await _row(pctx, req.execution_id)
    assert (row.status, row.error_code, row.retry_eligible) == ("failed", "finish_failed", True)
    assert row.finished_at is not None and row.error_message is None
    assert finished == ["failed"]  # the finished trace event is still written


# --- 2. a late finish never overwrites recovery -----------------------------------------------


async def test_late_finish_keeps_the_abandoned_verdict(pctx: Ctx) -> None:
    calls: list[str] = []

    async def on_finished(db: Any, row: PluginExecution) -> None:
        calls.append(row.status)

    req = _req(pctx, "test.slow.sleep@1.0.0", inputs={"seconds": 0.6})
    task = asyncio.create_task(
        executor.execute(
            pctx.maker, req, settings=pctx.settings, hooks=executor.Hooks(finished=on_finished)
        )
    )
    await asyncio.sleep(0.3)
    async with pctx.maker() as db:
        closed = await executor.abandon_running(db, execution_ids=[req.execution_id])
        await db.commit()
    assert closed and closed[0].status == "timed_out"
    res = await task
    row = await _row(pctx, req.execution_id)
    assert (row.status, row.error_code) == ("timed_out", "worker_lost")
    assert res.status == "timed_out" and res.error_code == "worker_lost"
    assert calls == []  # no finished hook for a discarded result


async def test_late_finish_on_the_orch_path_writes_one_finished_event(pctx: Ctx) -> None:
    defn = {
        **DEMO,
        "steps": [{"key": "nap", "plugin": "test.slow.sleep@1.0.0", "inputs": {"seconds": 0.6}}],
    }
    await _publish(pctx, defn)
    run = await _start(pctx)
    claim = await _claim_without_running(pctx)
    running = asyncio.create_task(run_plugin_step(claim, pctx.maker, pctx.settings))
    await asyncio.sleep(0.3)
    async with pctx.maker() as db:  # lease recovery while the handler is still running
        t = await db.get(OrchTask, run.id)
        step = await db.get(OrchStep, claim.step_id)
        assert t is not None and step is not None
        await task_store._recover_plugin_step(db, t, step, now=datetime.now(UTC))
        await db.commit()
    outcome = await running
    assert not outcome.ok
    async with pctx.maker() as db:
        execs = list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == run.id))
        )
        n_finished = await db.scalar(
            select(func.count())
            .select_from(OrchEvent)
            .where(OrchEvent.task_id == run.id, OrchEvent.event == "plugin_execution_finished")
        )
    assert [(x.status, x.error_code) for x in execs] == [("timed_out", "worker_lost")]
    assert n_finished == 1


# --- 3. stored error messages are redacted ----------------------------------------------------


def _leaky(ctx: Any, inp: kit.TextIn, cfg: Any) -> kit.EmptyOut:
    raise PluginError("leaky", "password=hunter2hunter2 at postgresql://app:pw1234@db/x")


async def test_stored_error_messages_are_redacted(pctx: Ctx) -> None:
    spec = kit._spec("test.fail.leaky", _leaky, kit.TextIn, kit.EmptyOut, caps={"test.fail"})
    catalogue.install(catalogue.Catalogue([*kit.ALL, spec]))
    async with pctx.maker() as db:
        await registry.sync_catalogue(db, [spec], actor="t")
        await db.commit()
    req = _req(pctx, spec.ref, inputs={"text": "x"})
    res = await executor.execute(pctx.maker, req, settings=pctx.settings)
    row = await _row(pctx, req.execution_id)
    for msg in (res.error_message, row.error_message):
        assert msg is not None and res.error_code == "leaky"
        assert "hunter2hunter2" not in msg and "pw1234" not in msg
        assert "postgresql://" in msg
