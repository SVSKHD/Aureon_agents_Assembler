"""Phase 3 integration wiring (docs/platform/phase3-notes/wire.md) on PostgreSQL through the
real worker pass: compile-stage policy and pinned checksums, the stop scope at dispatch,
revocation at dispatch / heartbeat / for dependents, and the db_clean tables.

No Freefall call and no model call is made. The stop-class plugin is a test-only in-process
`stop` (`test.wire.stop`); orch.freefall.task.cancel@1.1.0 stays a draft and is not touched.
(It is worker mode: graph plans refuse worker-mode plugins, and its submit counterpart is
approval-gated, which graphs also refuse; see wire.md.)
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.auth import AuditEvent, User
from app.models.orch import OrchSideEffect, OrchStep, OrchTask
from app.models.plugins import PluginExecution
from app.orchestrator import graph_store, policy_hooks
from app.plugins import catalogue, registry, workflows
from app.plugins import closure as closure_mod
from app.plugins.contract import (
    Category,
    NoConfig,
    PermissionContext,
    PluginContext,
    PluginSpec,
    Provenance,
    SideEffect,
    Strict,
)
from app.runtime.policy import PolicyDecision
from tests import graph_kit
from tests.graph_kit import GCtx, definition, drain, events, publish, start, step, steps_by_key

pytestmark = pytest.mark.db

ADD = "test.graph.add"
TEXT = "test.graph.text"
SLEEP = "test.graph.sleep_echo"
STOP = "test.wire.stop"


class StopIn(Strict):
    task_id: str


class StopOut(Strict):
    stopped: str


def stop_task(ctx: PluginContext, inp: StopIn, cfg: NoConfig) -> StopOut:
    return StopOut(stopped=inp.task_id)


STOP_SPEC = PluginSpec(
    plugin_id=STOP,
    name="Wire Stop",
    description="test-only stop-class plugin (side_effect=stop, approval-free like the cancel)",
    version="1.0.0",
    category=Category.control,
    capabilities=frozenset({"test.wire"}),
    input_model=StopIn,
    output_model=StopOut,
    handler=stop_task,
    provenance=Provenance(source_ref="tests.test_wire_db:stop_task"),
    side_effect=SideEffect.stop,
)
SPECS = [*graph_kit.ALL_SPECS, STOP_SPEC]


@pytest.fixture
async def wctx(db_clean: str, settings: Settings) -> AsyncIterator[GCtx]:
    from app.auth.security import hash_password

    engine = create_async_engine(db_clean, pool_size=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        users = [
            User(email=f"{n}@test.local", password_hash=hash_password("x" * 20), role_id=r)
            for n, r in (("admin", 1), ("user", 2), ("other", 2))
        ]
        db.add_all(users)
        await db.flush()
        ids = [u.id for u in users]
    catalogue.install(catalogue.Catalogue(SPECS))
    async with maker() as db:
        await registry.sync_catalogue(db, SPECS, actor="test")
        await db.commit()
    try:
        yield GCtx(maker, graph_kit.tuned(settings), ids[0], ids[1], ids[2], db_clean)
    finally:
        catalogue.install(None)
        await engine.dispose()


async def _revoke(ctx: GCtx, plugin: str, category: str = "defect") -> None:
    async with ctx.maker() as db:
        await registry.revoke(
            db,
            plugin,
            "1.0.0",
            reason="test",
            category=category,
            actor="admin",  # type: ignore[arg-type]
        )
        await db.commit()


async def _executions(ctx: GCtx, task_id: uuid.UUID) -> list[PluginExecution]:
    async with ctx.maker() as db:
        return list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == task_id))
        )


async def _submitted_by_run(ctx: GCtx, run_id: uuid.UUID, target: str) -> None:
    """A committed ledger record of the run's own Freefall submit (what the engine keeps for a
    submit; authorize_stop_target reads it)."""
    async with ctx.maker() as db:
        db.add(
            OrchSideEffect(
                idempotency_key=f"test-submit-{uuid.uuid4().hex}",
                task_id=run_id,
                plugin_id=registry.SUBMIT_PLUGIN,
                plugin_version="1.0.0",
                kind="external_write",
                target=target,
                status="committed",
                result={"task_id": target},
            )
        )
        await db.commit()


# --- 1. compile stage and pinned checksums ------------------------------------------------------


async def test_policy_is_consulted_at_compile_stage(
    wctx: GCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    real = workflows.resolve_policy

    def spy(row: Any, permission: PermissionContext, **kw: Any) -> PolicyDecision:
        calls.append({"ref": f"{row.plugin_id}@{row.version}", "user": permission.user_id, **kw})
        return real(row, permission, **kw)

    monkeypatch.setattr(workflows, "resolve_policy", spy)
    row = await publish(wctx, definition("w.compile", [step("a", ADD, inputs={"x": 1})]))
    pin = row.plan["plugins"][f"{ADD}@1.0.0"]
    async with wctx.maker() as db:
        pv = await registry.get_version(db, ADD, "1.0.0")
        assert pv is not None and pv.closure_checksum
        assert pin == {"checksum": pv.checksum, "closure_checksum": pv.closure_checksum}
    assert len(calls) == 1
    assert calls[0]["stage"] == "compile" and calls[0]["user"] is None
    assert calls[0]["integrity_ok"] is True and not calls[0].get("worker_available")

    task = await start(wctx, "w.compile")
    assert len(calls) == 2
    assert calls[1]["stage"] == "compile" and calls[1]["user"] == wctx.user_id
    done = await drain(wctx, task.id)
    assert done.status == "succeeded"


async def test_compile_refusals_and_deferred_codes(
    wctx: GCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*codes: str) -> Any:
        return lambda row, permission, **kw: PolicyDecision(None, codes)

    defn = definition("w.refuse", [step("a", ADD, inputs={"x": 1})])
    monkeypatch.setattr(workflows, "resolve_policy", refuse("network_unavailable"))
    with pytest.raises(workflows.WorkflowError) as e:
        await publish(wctx, defn)
    assert (e.value.status, e.value.code) == (422, "plugin_not_eligible")
    assert "network_unavailable" in e.value.message
    # owner- and launcher-dependent codes are deferred when the version is created...
    monkeypatch.setattr(
        workflows, "resolve_policy", refuse("permission_denied", "isolation_unavailable")
    )
    await publish(wctx, defn)
    # ...and the owner's scopes are final when a run is created
    with pytest.raises(workflows.WorkflowError) as e:
        await start(wctx, "w.refuse")
    assert (e.value.status, e.value.code) == (403, "scope_not_allowed")


async def test_checksum_change_after_pinning_is_refused(
    wctx: GCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    await publish(wctx, definition("w.pin", [step("a", ADD, inputs={"x": 1})]))
    real = closure_mod.closure_checksum

    def drifted(spec: Any) -> str | None:
        return "0" * 64 if spec is not None and spec.plugin_id == ADD else real(spec)

    monkeypatch.setattr(closure_mod, "closure_checksum", drifted)
    with pytest.raises(workflows.WorkflowError) as e:
        await start(wctx, "w.pin")
    assert (e.value.status, e.value.code) == (409, "integrity_mismatch")
    with pytest.raises(workflows.WorkflowError) as e:
        await publish(wctx, definition("w.pin2", [step("a", ADD, inputs={"x": 2})]))
    assert (e.value.status, e.value.code) == (409, "integrity_mismatch")
    monkeypatch.setattr(closure_mod, "closure_checksum", real)
    # a plan pin that differs from what verifies now is refused too
    async with wctx.maker() as db:
        with pytest.raises(workflows.WorkflowError) as e:
            await workflows.verify_pins(db, {f"{ADD}@1.0.0": {"closure_checksum": "f" * 64}})
        assert e.value.code == "integrity_mismatch"
        pins = await workflows.verify_pins(db, [f"{ADD}@1.0.0"])
        assert pins[f"{ADD}@1.0.0"].verified


# --- 2. stop scope at dispatch -------------------------------------------------------------------


async def test_stop_gate_dispatches_only_a_target_its_run_submitted(wctx: GCtx) -> None:
    await publish(wctx, definition("w.stop", [step("stop", STOP, inputs={"task_id": "ff-1"})]))
    ok = await start(wctx, "w.stop")
    await _submitted_by_run(wctx, ok.id, "ff-1")
    await drain(wctx, ok.id)
    assert await events(wctx, ok.id, "dispatch_refused") == []
    (ex,) = await _executions(wctx, ok.id)  # the gate let it through to the executor
    assert ex.plugin_id == STOP

    # Another run: the owner did submit ff-1 (other run, admin API), but not this run.
    bad = await start(wctx, "w.stop")
    async with wctx.maker() as db:
        db.add(
            AuditEvent(
                event_type="freefall_task_submitted",
                actor_user_id=wctx.user_id,
                details={"task_id": "ff-1"},
            )
        )
        await db.commit()
    done = await drain(wctx, bad.id)
    assert done.status == "failed"
    steps = await steps_by_key(wctx, bad.id)
    assert steps["stop"].status == "failed"
    assert steps["stop"].error_code == "stop_target_out_of_scope"
    assert steps["stop"].attempt == 1  # never retried blindly
    (ev,) = await events(wctx, bad.id, "dispatch_refused")
    assert ev.detail["codes"] == ["stop_target_out_of_scope"]
    assert ev.detail["stop_scope"] == "out_of_scope"
    assert await _executions(wctx, bad.id) == []  # nothing was dispatched


@pytest.mark.xfail(
    strict=True,
    reason="app/plugins/executor.py (lead-owned) calls check_eligible without "
    "stop_target_in_scope, so it refuses every in-process stop even after the dispatch gate "
    "authorized the target; it should call registry.stop_scope (wire.md)",
)
async def test_stop_step_in_scope_succeeds_end_to_end(wctx: GCtx) -> None:
    await publish(wctx, definition("w.stop", [step("stop", STOP, inputs={"task_id": "ff-1"})]))
    ok = await start(wctx, "w.stop")
    await _submitted_by_run(wctx, ok.id, "ff-1")
    done = await drain(wctx, ok.id)
    (ex,) = await _executions(wctx, ok.id)
    assert (done.status, ex.status, ex.output) == ("succeeded", "succeeded", {"stopped": "ff-1"})


async def test_stop_target_from_an_upstream_ref(wctx: GCtx) -> None:
    d = definition(
        "w.stopref",
        [
            step("mk", TEXT, inputs={"x": 7}),
            step("stop", STOP, depends_on=["mk"], input_refs={"task_id": "step:mk.text"}),
        ],
    )
    await publish(wctx, d)
    run = await start(wctx, "w.stopref")
    await _submitted_by_run(wctx, run.id, "7")
    await drain(wctx, run.id)
    assert await events(wctx, run.id, "dispatch_refused") == []
    assert {e.plugin_id for e in await _executions(wctx, run.id)} == {TEXT, STOP}
    # without the run's own record of "7" the same ref is refused at the gate
    other = await start(wctx, "w.stopref")
    await drain(wctx, other.id)
    (ev,) = await events(wctx, other.id, "dispatch_refused")
    assert ev.detail["codes"] == ["stop_target_out_of_scope"]


async def test_registry_stop_scope(wctx: GCtx) -> None:
    """The scope check the gate (and, once wired, the executor) uses: outside a run the
    owner's own submissions count, another owner's never; unresolvable refs are invalid."""
    async with wctx.maker() as db:
        row = await registry.get_version(db, STOP, "1.0.0")
        add = await registry.get_version(db, ADD, "1.0.0")
        assert row is not None and add is not None

        async def scope(owner: uuid.UUID, **kw: Any) -> Any:
            base: dict[str, Any] = {"inputs": {}, "input_refs": {}}
            base.update(kw)
            return await registry.stop_scope(
                db, row, correlation_id=uuid.uuid4(), owner_user_id=owner, run_id=None, **base
            )

        assert await registry.stop_scope(
            db, add, inputs={"task_id": "x"}, input_refs={}, correlation_id=uuid.uuid4(),
            owner_user_id=wctx.user_id, run_id=None,
        ) is None  # fmt: skip
        assert (await scope(wctx.user_id, inputs={"task_id": "ff-9"})).reason == "out_of_scope"
        db.add(
            AuditEvent(
                event_type="freefall_task_submitted",
                actor_user_id=wctx.user_id,
                details={"task_id": "ff-9"},
            )
        )
        await db.commit()
        got = await scope(wctx.user_id, inputs={"task_id": "ff-9"})
        assert (got.allowed, got.reason) == (True, "submitted_by_owner")
        assert not (await scope(wctx.other_id, inputs={"task_id": "ff-9"})).allowed
        bad_ref = {"task_id": f"exec:{uuid.uuid4()}"}
        assert (await scope(wctx.user_id, input_refs=bad_ref)).reason == "invalid_target"
        assert (await scope(wctx.user_id, inputs={"task_id": 5})).reason == "invalid_target"


# --- 3. revocation --------------------------------------------------------------------------


async def test_revoked_plugin_is_refused_at_dispatch(wctx: GCtx) -> None:
    d = definition(
        "w.rev",
        [step("a", ADD, inputs={"x": 1}), step("b", TEXT, depends_on=["a"], inputs={"x": 2})],
    )
    await publish(wctx, d)
    run = await start(wctx, "w.rev")
    await _revoke(wctx, TEXT)
    done = await drain(wctx, run.id)
    assert done.status == "failed"
    steps = await steps_by_key(wctx, run.id)
    assert steps["a"].status == "succeeded"
    assert (steps["b"].status, steps["b"].error_code) == ("failed", "plugin_revoked")
    (ev,) = await events(wctx, run.id, "dispatch_refused")
    assert ev.detail["codes"] == ["plugin_revoked"]
    assert {e.plugin_id for e in await _executions(wctx, run.id)} == {ADD}
    # and no new run can start
    with pytest.raises(workflows.WorkflowError) as e:
        await start(wctx, "w.rev")
    assert e.value.code == "plugin_not_eligible" and "plugin_revoked" in e.value.message


async def test_revoked_while_running_finishes_flagged_and_dependents_are_refused(
    wctx: GCtx,
) -> None:
    d = definition(
        "w.running",
        [
            step("slow", SLEEP, inputs={"seconds": 3.0, "value": 1}),
            step("dep", ADD, depends_on=["slow"], inputs={"x": 1}),
            step("done", ADD, depends_on=["slow"], inputs={"x": 2}, trigger_rule="all_done"),
            step("after", TEXT, depends_on=["dep"], inputs={"x": 3}, trigger_rule="all_done"),
            step("free", ADD, inputs={"x": 4}),
        ],
    )
    await publish(wctx, d)
    run = await start(wctx, "w.running")
    worker = asyncio.create_task(drain(wctx, run.id))
    for _ in range(100):
        await asyncio.sleep(0.1)
        async with wctx.maker() as db:
            running = await db.scalar(
                select(func.count())
                .select_from(PluginExecution)
                .where(
                    PluginExecution.run_id == run.id,
                    PluginExecution.plugin_id == SLEEP,
                    PluginExecution.status == "running",
                )
            )
        if running:
            break
    else:
        raise AssertionError("the slow step never started")
    await _revoke(wctx, SLEEP, "security")  # in-process: finish_flagged, never killed
    done = await worker
    steps = await steps_by_key(wctx, run.id)
    assert steps["slow"].status == "succeeded"
    assert steps["free"].status == "succeeded"
    for key in ("dep", "done", "after"):
        assert (steps[key].status, steps[key].skip_reason) == ("skipped", "upstream_revoked"), key
    async with wctx.maker() as db:
        ex = await db.get(PluginExecution, uuid.UUID(steps["slow"].output["execution_id"]))
        assert ex is not None and ex.status == "succeeded"
        assert ex.policy_violations == ["plugin_revoked"]
        assert await policy_hooks.flag_revoked(db, ex.id) is False  # once
    assert done.status in ("succeeded", "failed")
    assert {e.detail.get("action") for e in await events(wctx, run.id, "plugin_revoked")} == {
        "finish_flagged"
    }


async def test_step_finished_before_revocation_keeps_its_dependents(wctx: GCtx) -> None:
    from app.workers.orchestrator import run_once

    d = definition(
        "w.before",
        [step("a", ADD, inputs={"x": 1}), step("b", TEXT, depends_on=["a"], inputs={"x": 2})],
    )
    await publish(wctx, d)
    run = await start(wctx, "w.before")
    await run_once(wctx.maker, wctx.settings, worker_id="w1", freefall=None)  # runs `a` only
    steps = await steps_by_key(wctx, run.id)
    assert (steps["a"].status, steps["b"].status) == ("succeeded", "pending")
    await _revoke(wctx, ADD)
    done = await drain(wctx, run.id)
    assert done.status == "succeeded"
    steps = await steps_by_key(wctx, run.id)
    assert steps["b"].status == "succeeded"
    async with wctx.maker() as db:
        all_steps = list(await db.scalars(select(OrchStep).where(OrchStep.task_id == run.id)))
        assert await graph_store.revoked_before_finish(db, all_steps) == set()


async def test_heartbeat_action_follows_category_and_isolation(wctx: GCtx) -> None:
    await publish(wctx, definition("w.hb", [step("a", ADD, inputs={"x": 1})]))
    run = await start(wctx, "w.hb")
    await drain(wctx, run.id)
    steps = await steps_by_key(wctx, run.id)
    s = steps["a"]
    claim = graph_store.GraphClaim(
        task_id=run.id, owner_user_id=wctx.user_id, step_id=s.id, step_key="a", ordinal=s.ordinal,
        worker_id="w1", fence=s.fence, attempt=s.attempt, max_attempts=s.max_attempts,
        action=s.action, agent_id=s.agent_id, input={}, idempotent=True, side_effect="none",
        timeout_seconds=30, retry_backoff_seconds=0, correlation_id=None, workflow_id=None,
        workflow_version=None, plugin_id=ADD, plugin_version="1.0.0", python_only=False,
        checkpoint=None, checkpoint_seq=0, ready_at=None,
    )  # fmt: skip
    async with wctx.maker() as db:
        assert await policy_hooks.heartbeat_action(db, claim) == "none"
    await _revoke(wctx, ADD, "security")
    async with wctx.maker() as db:
        assert await policy_hooks.heartbeat_action(db, claim) == "finish_flagged"  # inproc
        await db.execute(
            text("UPDATE plugins.executions SET isolation = 'runc_hardened' WHERE id = :id"),
            {"id": uuid.UUID(s.output["execution_id"])},
        )
        await db.commit()
        assert await policy_hooks.heartbeat_action(db, claim) == "cancel_at_heartbeat"


async def test_cancel_at_heartbeat_cancels_the_execution(
    wctx: GCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker's heartbeat sets Hooks.cancelled when the revocation says
    `cancel_at_heartbeat` (a sandbox execution; simulated here for an in-process one, so the
    executor's wait is abandoned after the cancel grace)."""
    seen: list[str] = []

    async def cancel_now(db: Any, claim: graph_store.GraphClaim) -> str:
        seen.append(claim.step_key)
        return "cancel_at_heartbeat"

    monkeypatch.setattr(policy_hooks, "heartbeat_action", cancel_now)
    d = definition("w.kill", [step("slow", SLEEP, inputs={"seconds": 4.0, "value": 1})])
    await publish(wctx, d)
    run = await start(wctx, "w.kill")
    done = await drain(wctx, run.id)
    assert seen and done.status == "failed"
    steps = await steps_by_key(wctx, run.id)
    assert (steps["slow"].status, steps["slow"].error_code) == ("failed", "plugin_revoked")
    (ex,) = await _executions(wctx, run.id)
    assert ex.status == "cancelled"


# --- 5. db_clean ---------------------------------------------------------------------------------


async def test_db_clean_empties_the_request_tables(wctx: GCtx) -> None:
    from tests.conftest import DB_CLEAN_TRUNCATE

    await publish(wctx, definition("w.clean", [step("a", ADD, inputs={"x": 1})]))
    run = await start(wctx, "w.clean")
    async with wctx.maker() as db:
        await db.execute(
            text(
                "INSERT INTO plugins.lifecycle_requests (actor_user_id, idempotency_key,"
                " operation, plugin_id, version, request_digest, result, created_at)"
                " VALUES (:u, 'k-1', 'disable', :p, '1.0.0', :d, '{}'::jsonb, now())"
            ),
            {"u": wctx.admin_id, "p": ADD, "d": hashlib.sha256(b"x").hexdigest()},
        )
        await db.execute(
            text(
                "INSERT INTO orch.control_requests (user_id, idempotency_key, task_id, action,"
                " request_digest) VALUES (:u, 'k-1', :t, 'pause', :d)"
            ),
            {"u": wctx.user_id, "t": run.id, "d": hashlib.sha256(b"y").hexdigest()},
        )
        await db.commit()
        await db.execute(text(DB_CLEAN_TRUNCATE))
        await db.commit()
        for table in ("plugins.lifecycle_requests", "orch.control_requests", "orch.tasks"):
            assert await db.scalar(text(f"SELECT count(*) FROM {table}")) == 0, table
        assert await db.scalar(select(func.count()).select_from(OrchTask)) == 0
