"""The REAL built-in catalogue (app.plugins.library + future contracts) through the runtime:
registration states, idempotent re-sync (stable checksums), worker-mode actions staying
non-executable, and a three-plugin library workflow run by the orchestrator worker with zero
AI calls (counted with app.ai.attribution)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.attribution import ai_usage_for, forbid_model_calls
from app.core.config import Settings
from app.models.ai import Artifact
from app.models.auth import User
from app.models.orch import OrchTask
from app.models.plugins import PluginExecution, PluginVersion
from app.orchestrator.scopes import scopes_for_role
from app.plugins import catalogue, executor, registry, workflows
from app.plugins.contract import ExecutionRequest, PermissionContext
from app.plugins.workflows import WorkflowDefinition
from app.workers.orchestrator import run_once

pytestmark = pytest.mark.db


@dataclass
class Env:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    user_id: uuid.UUID


@pytest.fixture
async def env(db_clean: str, settings: Settings) -> AsyncIterator[Env]:
    from app.auth.security import hash_password

    engine = create_async_engine(db_clean)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        u = User(email="u@test.local", password_hash=hash_password("x" * 12), role_id=2)
        db.add(u)
        await db.flush()
        uid = u.id
    catalogue.install(None)  # the real built-ins
    await catalogue.sync_at_startup(maker, settings, where="test")
    try:
        yield Env(maker, settings, uid)
    finally:
        await engine.dispose()


async def test_real_catalogue_registers_with_the_right_states(env: Env) -> None:
    specs = catalogue.current().specs()
    async with env.maker() as db:
        rows = {(v.plugin_id, v.version): v for v in await db.scalars(select(PluginVersion))}
    assert len(rows) == len(specs) >= 49
    for s in specs:
        row = rows[(s.plugin_id, s.version)]
        executable = registry.is_builtin_executable(s)
        assert row.lifecycle == ("active" if executable else "draft"), s.ref
        if executable:
            assert row.test_evidence["test_refs"] == list(s.provenance.test_refs), s.ref
    for ref in (
        "orch.freefall.capabilities",
        "orch.freefall.task.submit",
        "orch.freefall.task.cancel",
    ):
        row = rows[(ref, "1.0.0")]
        assert (row.lifecycle, row.execution_mode) == ("draft", "worker")
        assert registry.check_eligible(row, PermissionContext(scopes=scopes_for_role("admin")))
    # A second sync (another process starting) changes nothing: checksums are stable.
    async with env.maker() as db:
        report = await registry.sync_catalogue(db, specs, actor="again")
        await db.commit()
    assert report.inserted == [] and report.conflicts == []


async def test_worker_mode_action_is_refused_by_the_executor(env: Env) -> None:
    r = await executor.execute(
        env.maker,
        ExecutionRequest(
            correlation_id=uuid.uuid4(),
            plugin_id="orch.freefall.capabilities",
            plugin_version="1.0.0",
            permission=PermissionContext(user_id=env.user_id, scopes=scopes_for_role("admin")),
            idempotency_key="ff-direct",
        ),
    )
    assert r.status == "refused" and r.error_code == "lifecycle_draft"


LIB_FLOW = {
    "id": "demo.csv_stats_report",
    "title": "CSV statistics report",
    "steps": [
        {"key": "parse", "plugin": "data.csv.parse@1.0.0",
         "inputs": {"text": "item,qty,price\na,2,1.5\nb,5,2.0\nc,1,10\n"}},
        {"key": "stats", "plugin": "analysis.stats.summary@1.0.0",
         "input_refs": {"table": "step:parse.table"}},
        {"key": "report", "plugin": "report.artifact.draft@1.0.0",
         "inputs": {"kind": "json", "title": "Stats"}, "input_refs": {"data": "step:stats"}},
    ],
}  # fmt: skip


async def test_library_workflow_runs_with_zero_ai_calls(env: Env) -> None:
    async with env.maker() as db:
        await workflows.create_version(
            db, WorkflowDefinition.model_validate(LIB_FLOW), actor="admin", settings=env.settings
        )
        started = await workflows.start_run(
            db,
            LIB_FLOW["id"],  # type: ignore[arg-type]
            1,
            owner_user_id=env.user_id,
            scopes=scopes_for_role("user"),
            settings=env.settings,
            idempotency_key="lib-run-0001",
        )
        await db.commit()
    task_id = started.task.id
    with forbid_model_calls() as guard:
        for _ in range(8):
            await run_once(env.maker, env.settings, worker_id="w", freefall=None)
    guard.assert_none()
    async with env.maker() as db:
        task = await db.get(OrchTask, task_id)
        execs = list(
            await db.scalars(
                select(PluginExecution)
                .where(PluginExecution.run_id == task_id)
                .order_by(PluginExecution.started_at)
            )
        )
        usage = await ai_usage_for(db, run_id=task_id)
        arts = await db.scalar(
            select(func.count()).select_from(Artifact).where(Artifact.user_id == env.user_id)
        )
    assert task is not None and task.status == "succeeded", [x.error_code for x in execs]
    assert [x.plugin_id for x in execs] == [
        "data.csv.parse", "analysis.stats.summary", "report.artifact.draft"
    ]  # fmt: skip
    assert all(x.status == "succeeded" and x.python_only and x.ai_calls == 0 for x in execs)
    assert usage.calls == 0 and arts == 1
    assert execs[2].artifact_refs and execs[1].output["row_count"] == 3  # type: ignore[index]


async def test_a_120s_builtin_is_clamped_to_the_lease_cap_not_refused(env: Env) -> None:
    """data.csv.parse declares 120 s; orch steps must end 15 s before the lease (105 s)."""
    from app.models.orch import OrchStep
    from app.orchestrator.task_store import TaskError

    cap = env.settings.ORCH_TASK_LEASE_SECONDS - 15
    spec = catalogue.current().get("data.csv.parse", "1.0.0")
    assert spec is not None and spec.limits.timeout_seconds > cap
    flow = {
        "id": "demo.timeouts",
        "title": "Timeouts",
        "steps": [
            {"key": "default", "plugin": "data.csv.parse@1.0.0", "inputs": {"text": "a\n1\n"}},
            {"key": "short", "plugin": "data.csv.parse@1.0.0", "inputs": {"text": "a\n1\n"},
             "timeout_seconds": 30},
        ],
    }  # fmt: skip
    async with env.maker() as db:
        await workflows.create_version(
            db, WorkflowDefinition.model_validate(flow), actor="admin", settings=env.settings
        )
        started = await workflows.start_run(
            db,
            "demo.timeouts",
            1,
            owner_user_id=env.user_id,
            scopes=scopes_for_role("user"),
            settings=env.settings,
            idempotency_key="timeouts-0001",
        )
        await db.commit()
        steps = list(
            await db.scalars(
                select(OrchStep)
                .where(OrchStep.task_id == started.task.id)
                .order_by(OrchStep.ordinal)
            )
        )
        assert [s.timeout_seconds for s in steps] == [cap, 30]
        too_long = {**flow, "id": "demo.too_long",
                    "steps": [{**flow["steps"][0], "timeout_seconds": cap + 1}]}  # fmt: skip
        with pytest.raises(TaskError) as err:
            await workflows.create_version(
                db, WorkflowDefinition.model_validate(too_long), actor="a", settings=env.settings
            )
        assert err.value.code == "timeout_exceeds_lease"
    for _ in range(4):
        await run_once(env.maker, env.settings, worker_id="w", freefall=None)
    async with env.maker() as db:
        task = await db.get(OrchTask, started.task.id)
        execs = list(
            await db.scalars(
                select(PluginExecution).where(PluginExecution.run_id == started.task.id)
            )
        )
    assert task is not None and task.status == "succeeded"
    assert sorted(x.resource["timeout_seconds"] for x in execs) == [30, cap]
