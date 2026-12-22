# ruff: noqa: F811  (the shared `pctx` fixture is imported, then requested by name)
"""Plugin steps on the EXISTING orch engine: workflow versions, runs through `run_once`,
trace completeness (survives a new DB session), retries, lease recovery after a worker dies,
and creation-time validation."""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.models.ai import Artifact, Usage
from app.models.orch import OrchEvent, OrchStep, OrchTask, OrchWorkflowVersion
from app.models.plugins import PluginExecution
from app.orchestrator import task_store
from app.orchestrator.scopes import scopes_for_role
from app.orchestrator.task_runner import run_plugin_step
from app.orchestrator.task_store import StepIn, TaskError, TaskIn
from app.plugins import metrics, workflows
from app.plugins.workflows import WorkflowDefinition
from app.services.approvals import ApprovalGate
from app.workers.orchestrator import run_once
from tests.test_plugins_kit import Ctx, pctx  # noqa: F401  (fixture)

pytestmark = pytest.mark.db

DEMO = {
    "id": "demo.text_report",
    "title": "Text report",
    "description": "upper-case a text, count its words, write a markdown report",
    "steps": [
        {"key": "upper", "plugin": "test.text.upper@1.0.0",
         "inputs": {"text": "hello plugin world"}},
        {"key": "count", "plugin": "test.text.count@1.0.0",
         "input_refs": {"text": "step:upper.text"}},
        {
            "key": "report",
            "plugin": "test.report.markdown@1.0.0",
            "inputs": {"title": "Words"},
            "input_refs": {"body": "step:upper.text"},
        },
    ],
}  # fmt: skip


async def _publish(ctx: Ctx, defn: dict[str, Any] = DEMO) -> OrchWorkflowVersion:
    async with ctx.maker() as db:
        row, _ = await workflows.create_version(
            db, WorkflowDefinition.model_validate(defn), actor="admin", settings=ctx.settings
        )
        await db.commit()
        return row


async def _start(ctx: Ctx, version: int = 1, key: str = "run-key-0001", **kw: Any) -> OrchTask:
    async with ctx.maker() as db:
        started = await workflows.start_run(
            db,
            DEMO["id"],
            version,
            owner_user_id=ctx.user_id,
            scopes=scopes_for_role("user"),
            settings=ctx.settings,
            idempotency_key=key,
            **kw,
        )
        await db.commit()
        return started.task


async def _drain(ctx: Ctx, task_id: uuid.UUID, *, max_passes: int = 12) -> OrchTask:
    for _ in range(max_passes):
        await run_once(ctx.maker, ctx.settings, worker_id="w1", freefall=None)
        async with ctx.maker() as db:
            task = await db.get(OrchTask, task_id)
            assert task is not None
            if task.status in ("succeeded", "failed", "cancelled"):
                return task
    raise AssertionError("task did not finish")


async def test_workflow_versions_are_immutable_and_deduplicated(pctx: Ctx) -> None:
    v1 = await _publish(pctx)
    again = await _publish(pctx)
    assert (v1.version, again.version, again.id) == (1, 1, v1.id)
    changed = {**DEMO, "steps": [*DEMO["steps"][:2]]}
    v2 = await _publish(pctx, changed)
    assert v2.version == 2 and v2.sha256 != v1.sha256
    async with pctx.maker() as db:
        with pytest.raises(DBAPIError, match="immutable"):
            await db.execute(text("UPDATE orch.workflow_versions SET created_by = 'x'"))
        await db.rollback()
        compat = await workflows.compatible_workflow_versions(db, "test.text.upper", "1.0.0")
        none = await workflows.compatible_workflow_versions(db, "test.text.upper", "1.1.0")
    assert compat == [("demo.text_report", 1), ("demo.text_report", 2)] and none == []


@pytest.mark.parametrize(
    ("steps", "code"),
    [
        ([{"key": "a", "plugin": "test.text.upper@^1.0.0"}], "bad_plugin_ref"),
        ([{"key": "a", "plugin": "test.text.upper@9.9.9"}], "unknown_plugin_version"),
        ([{"key": "a", "plugin": "test.generated.summarise@0.1.0"}], "plugin_not_active"),
        ([{"key": "a", "plugin": "test.write.gated@1.0.0"}], "plugin_not_eligible"),
        ([{"key": "a", "plugin": "test.text.count@1.0.0", "input_refs": {"text": "step:b"}},
          {"key": "b", "plugin": "test.text.upper@1.0.0"}], "invalid_definition"),
        ([{"key": "a", "plugin": "test.text.upper@1.0.0", "config": {"nope": 1}}],
         "invalid_definition"),
    ],
)  # fmt: skip
async def test_invalid_definitions_are_refused(pctx: Ctx, steps: list[Any], code: str) -> None:
    async with pctx.maker() as db:
        with pytest.raises(TaskError) as err:
            await workflows.create_version(
                db,
                WorkflowDefinition.model_validate({"id": "bad.wf", "title": "x", "steps": steps}),
                actor="a",
                settings=pctx.settings,
            )
    assert err.value.code == code


async def test_three_step_run_is_python_only_and_fully_traced(pctx: Ctx) -> None:
    await _publish(pctx)
    task = await _start(pctx)
    assert task.workflow_id == "demo.text_report" and task.workflow_version == 1
    corr = task.correlation_id
    assert corr is not None
    done = await _drain(pctx, task.id)
    assert done.status == "succeeded"

    # A fresh engine/session: everything below is read back from the database only.
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(kit_url())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            steps = list(
                await db.scalars(
                    select(OrchStep).where(OrchStep.task_id == task.id).order_by(OrchStep.ordinal)
                )
            )
            execs = list(
                await db.scalars(
                    select(PluginExecution)
                    .where(PluginExecution.run_id == task.id)
                    .order_by(PluginExecution.started_at)
                )
            )
            events = list(
                await db.scalars(
                    select(OrchEvent).where(OrchEvent.task_id == task.id).order_by(OrchEvent.id)
                )
            )
            ai = await db.scalar(
                select(func.count()).select_from(Usage).where(Usage.correlation_id == corr)
            )
            arts = await db.scalar(select(func.count()).select_from(Artifact))
    finally:
        await engine.dispose()

    assert [s.status for s in steps] == ["succeeded"] * 3
    assert [s.plugin_id for s in steps] == [
        "test.text.upper", "test.text.count", "test.report.markdown"
    ]  # fmt: skip
    assert len(execs) == 3 and all(x.python_only and x.ai_calls == 0 for x in execs)
    assert all(x.correlation_id == corr and x.workflow_id == "demo.text_report" for x in execs)
    assert {x.step_id for x in execs} == {s.id for s in steps}
    for s in steps:
        assert s.output["execution_id"] in {str(x.id) for x in execs}
    by_key = {x.plugin_id: x for x in execs}
    assert by_key["test.text.count"].output == {"words": 3}
    assert (
        by_key["test.text.count"]
        .input_refs["text"]
        .startswith(f"exec:{by_key['test.text.upper'].id}")
    )
    assert ai == 0 and arts == 1

    # every step: started -> plugin started -> plugin finished -> succeeded, linked by parents
    uuids = {e.event_uuid: e for e in events}
    assert all(e.correlation_id == corr for e in events)
    roots = [e for e in events if e.parent_event_uuid is None]
    assert [r.event for r in roots] == ["created"]
    assert all(e.parent_event_uuid in uuids for e in events if e.parent_event_uuid)
    for s in steps:
        seq = [e for e in events if e.step_id == s.id]
        assert [e.event for e in seq] == [
            "step_started", "plugin_execution_started", "plugin_execution_finished",
            "step_succeeded",
        ]  # fmt: skip
        for prev, nxt in itertools.pairwise(seq):
            assert nxt.parent_event_uuid == prev.event_uuid
        fin = seq[2]
        assert fin.execution_id is not None and fin.status == "succeeded"
        assert fin.plugin_id == s.plugin_id and fin.plugin_version == s.plugin_version
        assert fin.detail["ai_calls"] == 0 and fin.detail["output_digest"]
        assert seq[3].execution_id == fin.execution_id

    # metrics are computed from these rows
    async with pctx.maker() as db:
        summary = await metrics.summary(db, metrics.Scope())
    assert summary.totals.ran == 3 and summary.totals.python_only == 3
    assert summary.ai_dependency_ratio == 0 and summary.ai_calls == 0
    assert summary.estimated_avoided_ai_calls == 1  # upper declares replaces_ai_purpose


def kit_url() -> str:
    import os

    url = os.environ.get("TEST_DATABASE_URL")
    assert url
    return url


async def test_reuse_across_runs_and_idempotent_start(pctx: Ctx) -> None:
    await _publish(pctx)
    t1 = await _start(pctx, key="run-key-aaaa")
    t1_again = await _start(pctx, key="run-key-aaaa")
    assert t1_again.id == t1.id
    t2 = await _start(pctx, key="run-key-bbbb", inputs={"upper": {"text": "x y"}})
    await _drain(pctx, t1.id)
    await _drain(pctx, t2.id)
    async with pctx.maker() as db:
        usage = {u.plugin_id: u for u in await metrics.per_plugin(db, metrics.Scope())}
    assert usage["test.text.count"].distinct_runs == 2
    assert usage["test.text.count"].distinct_workflows == 1
    assert usage["test.text.upper"].executions == 2


async def test_plugin_step_retries_with_a_new_execution(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        task, _ = await task_store.create_task(
            db,
            owner_user_id=pctx.user_id,
            actor="u",
            body=TaskIn(
                title="flaky",
                steps=[
                    StepIn(
                        name="flaky",
                        agent_id="plugins",
                        action="plugin:test.flaky.count@1.0.0",
                        input={"inputs": {"text": "retry-me"}},
                        max_attempts=2,
                        retry_backoff_seconds=0,
                    )
                ],
            ),
            idempotency_key="flaky-key-1",
            scopes=scopes_for_role("user"),
            settings=pctx.settings,
        )
        await db.commit()
    done = await _drain(pctx, task.id)
    assert done.status == "succeeded"
    async with pctx.maker() as db:
        execs = list(
            await db.scalars(
                select(PluginExecution)
                .where(PluginExecution.run_id == task.id)
                .order_by(PluginExecution.attempt)
            )
        )
        events = [
            e.event
            for e in await db.scalars(
                select(OrchEvent).where(OrchEvent.task_id == task.id).order_by(OrchEvent.id)
            )
        ]
    assert [(x.attempt, x.status) for x in execs] == [(1, "failed"), (2, "succeeded")]
    assert execs[0].error_class == "internal_error" and execs[0].retry_eligible
    assert "step_retry" in events


async def test_final_plugin_errors_fail_the_task_without_retry(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        task, _ = await task_store.create_task(
            db,
            owner_user_id=pctx.user_id,
            actor="u",
            body=TaskIn(
                title="domain",
                steps=[
                    StepIn(
                        name="d",
                        agent_id="plugins",
                        action="plugin:test.fail.domain@1.0.0",
                        input={"inputs": {"text": "x"}},
                        max_attempts=3,
                    )
                ],
            ),
            idempotency_key="domain-key-1",
            scopes=scopes_for_role("user"),
            settings=pctx.settings,
        )
        await db.commit()
    done = await _drain(pctx, task.id)
    async with pctx.maker() as db:
        step = await db.scalar(select(OrchStep).where(OrchStep.task_id == task.id))
    assert done.status == "failed" and step is not None
    assert (step.error_code, step.attempt) == ("plugin_plugin_error", 1)


@pytest.mark.parametrize(
    ("action", "input_", "status", "code"),
    [
        ("plugin:test.text.upper@latest", {}, 422, "bad_plugin_ref"),
        ("test.text.upper@1.0.0", {}, 422, "unknown_action"),
        ("plugin:test.nope.x@1.0.0", {}, 422, "unknown_plugin_version"),
        ("plugin:test.scoped.read@1.0.0", {}, 403, "scope_not_allowed"),
        ("plugin:test.write.gated@1.0.0", {}, 422, "plugin_not_eligible"),
        ("plugin:test.generated.summarise@0.1.0", {}, 422, "plugin_not_eligible"),
        ("plugin:test.text.upper@1.0.0", {"inputs": {}, "extra": 1}, 422, "invalid_step_input"),
        ("plugin:test.text.upper@1.0.0", {"input_refs": {"text": "step:1"}}, 422,
         "invalid_step_input"),
        ("plugin:test.text.upper@1.0.0", {"input_refs": {"text": "file:///etc/passwd"}}, 422,
         "invalid_step_input"),
        ("plugin:test.text.upper@1.0.0", {"config": {"bad": True}}, 422, "invalid_step_input"),
    ],
)  # fmt: skip
async def test_create_task_validates_plugin_steps(
    pctx: Ctx, action: str, input_: dict[str, Any], status: int, code: str
) -> None:
    async with pctx.maker() as db:
        with pytest.raises(TaskError) as err:
            await task_store.create_task(
                db,
                owner_user_id=pctx.user_id,
                actor="u",
                body=TaskIn(
                    title="x",
                    steps=[StepIn(name="s", agent_id="plugins", action=action, input=input_)],
                ),
                idempotency_key="bad-key-0001",
                scopes=scopes_for_role("user"),
                settings=pctx.settings,
            )
    assert (err.value.status, err.value.code) == (status, code)


async def test_admin_scoped_plugin_runs_for_an_admin(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        task, _ = await task_store.create_task(
            db,
            owner_user_id=pctx.admin_id,
            actor="a",
            body=TaskIn(
                title="scoped",
                steps=[
                    StepIn(
                        name="s",
                        agent_id="plugins",
                        action="plugin:test.scoped.read@1.0.0",
                        input={"inputs": {"text": "one two"}},
                    )
                ],
            ),
            idempotency_key="admin-key-01",
            scopes=scopes_for_role("admin"),
            settings=pctx.settings,
        )
        await db.commit()
    assert (await _drain(pctx, task.id)).status == "succeeded"


async def _claim_without_running(ctx: Ctx) -> task_store.Claim:
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:
        claims = await task_store.claim_due(db, worker_id="dead", settings=ctx.settings, gate=gate)
        await db.commit()
    assert len(claims) == 1
    return claims[0]


async def test_worker_death_before_the_execution_is_retried_via_leases(pctx: Ctx) -> None:
    defn = {**DEMO, "steps": [{**DEMO["steps"][0], "max_attempts": 2, "retry_backoff_seconds": 0}]}
    await _publish(pctx, defn)
    task = await _start(pctx)
    await _claim_without_running(pctx)  # worker "dead" took the lease and vanished
    later = datetime.now(UTC) + timedelta(seconds=pctx.settings.ORCH_TASK_LEASE_SECONDS + 5)
    await run_once(pctx.maker, pctx.settings, worker_id="w2", freefall=None, now=later)
    done = await _drain(pctx, task.id)
    assert done.status == "succeeded"
    async with pctx.maker() as db:
        events = [
            e.event
            for e in await db.scalars(
                select(OrchEvent).where(OrchEvent.task_id == task.id).order_by(OrchEvent.id)
            )
        ]
        execs = list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == task.id))
        )
    assert "lease_expired" in events and "step_retry" in events
    assert [x.attempt for x in execs] == [2] and execs[0].status == "succeeded"


async def test_worker_death_after_the_execution_keeps_its_result(pctx: Ctx) -> None:
    defn = {**DEMO, "steps": [DEMO["steps"][0]]}
    await _publish(pctx, defn)
    task = await _start(pctx)
    claim = await _claim_without_running(pctx)
    # The plugin ran and recorded its execution, then the worker died before finish_step.
    outcome = await run_plugin_step(claim, pctx.maker, pctx.settings)
    assert outcome.ok
    later = datetime.now(UTC) + timedelta(seconds=pctx.settings.ORCH_TASK_LEASE_SECONDS + 5)
    await run_once(pctx.maker, pctx.settings, worker_id="w2", freefall=None, now=later)
    done = await _drain(pctx, task.id)
    assert done.status == "succeeded"
    async with pctx.maker() as db:
        execs = list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == task.id))
        )
        step = await db.scalar(select(OrchStep).where(OrchStep.task_id == task.id))
    assert len(execs) == 1 and step is not None and step.attempt == 1  # no second run
    assert step.output["execution_id"] == str(execs[0].id)


async def test_worker_death_mid_execution_closes_the_running_row(pctx: Ctx) -> None:
    defn = {**DEMO, "steps": [{**DEMO["steps"][0], "max_attempts": 2, "retry_backoff_seconds": 0}]}
    await _publish(pctx, defn)
    task = await _start(pctx)
    claim = await _claim_without_running(pctx)
    await run_plugin_step(claim, pctx.maker, pctx.settings)
    async with pctx.maker() as db:  # as if the process died inside the handler
        await db.execute(
            text(
                "UPDATE plugins.executions SET status='running', finished_at=NULL, output=NULL "
                "WHERE run_id = :t"
            ),
            {"t": task.id},
        )
        await db.commit()
    later = datetime.now(UTC) + timedelta(seconds=pctx.settings.ORCH_TASK_LEASE_SECONDS + 5)
    await run_once(pctx.maker, pctx.settings, worker_id="w2", freefall=None, now=later)
    done = await _drain(pctx, task.id)
    async with pctx.maker() as db:
        execs = list(
            await db.scalars(
                select(PluginExecution)
                .where(PluginExecution.run_id == task.id)
                .order_by(PluginExecution.attempt)
            )
        )
    assert done.status == "succeeded"
    assert [(x.attempt, x.status, x.error_code) for x in execs] == [
        (1, "timed_out", "worker_lost"), (2, "succeeded", None)
    ]  # fmt: skip


async def test_ad_hoc_freefall_tasks_are_unchanged_but_get_a_correlation(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        task, _ = await task_store.create_task(
            db,
            owner_user_id=pctx.admin_id,
            actor="a",
            body=TaskIn(
                title="caps",
                steps=[StepIn(name="c", agent_id="freefall", action="freefall.capabilities")],
            ),
            idempotency_key="ff-key-00001",
            scopes=scopes_for_role("admin"),
            settings=pctx.settings,
        )
        await db.commit()
    done = await _drain(pctx, task.id)
    assert done.status == "failed"  # no Freefall configured: not_configured, as before
    async with pctx.maker() as db:
        step = await db.scalar(select(OrchStep).where(OrchStep.task_id == task.id))
        events = list(await db.scalars(select(OrchEvent).where(OrchEvent.task_id == task.id)))
    assert step is not None and step.error_code == "not_configured" and step.plugin_id is None
    assert task.correlation_id and all(e.correlation_id == task.correlation_id for e in events)


async def test_deprecated_versions_run_with_a_warning_on_the_trace(pctx: Ctx) -> None:
    from app.plugins import registry
    from app.plugins.contract import Lifecycle

    async with pctx.maker() as db:
        task, _ = await task_store.create_task(
            db,
            owner_user_id=pctx.user_id,
            actor="u",
            body=TaskIn(
                title="old",
                steps=[
                    StepIn(
                        name="c",
                        agent_id="plugins",
                        action="plugin:test.text.count@1.0.0",
                        input={"inputs": {"text": "a b"}},
                    )
                ],
            ),
            idempotency_key="deprecated-01",
            scopes=scopes_for_role("user"),
            settings=pctx.settings,
        )
        await registry.transition(
            db, "test.text.count", "1.0.0", Lifecycle.deprecated, actor="admin", reason="v2"
        )
        await db.commit()
    assert (await _drain(pctx, task.id)).status == "succeeded"
    async with pctx.maker() as db:
        started = await db.scalar(
            select(OrchEvent).where(
                OrchEvent.task_id == task.id, OrchEvent.event == "plugin_execution_started"
            )
        )
    assert started is not None and started.detail["warning"] == "plugin_version_deprecated"


async def test_plugin_step_timeout_is_min_of_asked_plugin_and_lease(pctx: Ctx) -> None:
    async with pctx.maker() as db:
        task, _ = await task_store.create_task(
            db,
            owner_user_id=pctx.user_id,
            actor="u",
            body=TaskIn(
                title="t",
                steps=[
                    StepIn(
                        name="a",
                        agent_id="plugins",
                        action="plugin:test.slow.sleep@1.0.0",
                        input={"inputs": {"seconds": 0}},
                        timeout_seconds=60,
                    ),
                    StepIn(
                        name="b",
                        agent_id="plugins",
                        action="plugin:test.text.count@1.0.0",
                        input={"inputs": {"text": "x"}},
                    ),
                ],
            ),
            idempotency_key="timeout-key-1",
            scopes=scopes_for_role("user"),
            settings=pctx.settings,
        )
        await db.commit()
        steps = await task_store.list_steps(db, task.id)
    assert [s.timeout_seconds for s in steps] == [1, 30]  # plugin limits: 1 s and 30 s
    with pytest.raises(TaskError) as err:
        async with pctx.maker() as db:
            await task_store.create_task(
                db,
                owner_user_id=pctx.user_id,
                actor="u",
                body=TaskIn(
                    title="t",
                    steps=[
                        StepIn(
                            name="a",
                            agent_id="plugins",
                            action="plugin:test.text.count@1.0.0",
                            input={"inputs": {"text": "x"}},
                            timeout_seconds=900,
                        )
                    ],
                ),
                idempotency_key="timeout-key-2",
                scopes=scopes_for_role("user"),
                settings=pctx.settings,
            )
    assert err.value.code == "timeout_exceeds_lease"
