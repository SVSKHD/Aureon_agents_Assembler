# ruff: noqa: F811  (the shared `gctx` fixture is imported, then requested by name)
"""Phase 3 security review (workstream T): findings that need Postgres (graph engine,
revocation, retention). See docs/platform/phase3-notes/security-review.md.

`xfail(strict=True)` marks an unfixed finding: the test fails today and XPASSes (failing the
suite) once the finding is fixed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.plugins import PluginExecution
from app.orchestrator import graph_store
from app.orchestrator.task_store import TaskError
from app.plugins import registry
from app.services.runtime_retention import purge_history
from app.workers.orchestrator import run_once
from tests.graph_kit import (
    GCtx,
    definition,
    drain,
    gctx,  # noqa: F401  (fixture)
    publish,
    start,
    step,
    steps_by_key,
)

pytestmark = pytest.mark.db

ADD = "test.graph.add"


async def _passes(ctx: GCtx, n: int) -> None:
    for _ in range(n):
        await run_once(ctx.maker, ctx.settings, worker_id="w1", freefall=None)


# --- SR-03: revocation is never applied to running executions or their dependents -----------


async def test_sr03_revoked_plugin_dependents_are_skipped(gctx: GCtx) -> None:
    d = definition(
        "sr.revoke",
        [
            step("slow", "test.graph.sleep_echo", inputs={"seconds": 3, "value": 1}),
            step("after", ADD, depends_on=["slow"], inputs={"x": 1}),
        ],
    )
    await publish(gctx, d)
    task = await start(gctx, "sr.revoke")
    runner = asyncio.create_task(drain(gctx, task.id))
    for _ in range(40):  # wait until the slow step is executing
        await asyncio.sleep(0.1)
        if (await steps_by_key(gctx, task.id))["slow"].status == "running":
            break
    async with gctx.maker() as db:
        await registry.revoke(
            db, "test.graph.sleep_echo", "1.0.0", reason="malicious build",
            category="security", actor="admin",
        )  # fmt: skip
        await db.commit()
    await runner
    s = await steps_by_key(gctx, task.id)
    async with gctx.maker() as db:
        ex = await db.scalar(select(PluginExecution).where(PluginExecution.step_id == s["slow"].id))
    flagged = ex is not None and "plugin_revoked" in (ex.policy_violations or [])
    seen = (s["slow"].status, ex.policy_violations if ex else None, s["after"].status)
    assert flagged, seen
    assert s["after"].status == "skipped" and s["after"].skip_reason == "upstream_revoked", seen


# --- SR-04: foreach child keys are truncated to 64 chars and collide ------------------------


def _poison(key: str) -> dict:
    return definition(
        "sr.poison",
        [
            step("src", "test.graph.items", inputs={"n": 2}),
            step(
                key, ADD, depends_on=["src"],
                foreach={"items": "step:src.items", "max_items": 4},
                inputs={"x": {"$item": ""}},
            ),
        ],
    )  # fmt: skip


async def test_sr04_long_foreach_key_is_refused_at_compile(gctx: GCtx) -> None:
    from app.plugins.workflows import WorkflowError
    from app.workflows.compiler import MAX_FOREACH_KEY_CHARS

    long_key = "f" + "x" * 63  # valid step key: ^[a-z][a-z0-9_]{0,63}$
    with pytest.raises(WorkflowError) as e:
        await publish(gctx, _poison(long_key))
    assert (e.value.status, e.value.code) == (422, "step_key_too_long")
    ok_key = "f" + "x" * (MAX_FOREACH_KEY_CHARS - 1)
    await publish(gctx, _poison(ok_key))
    p = await start(gctx, "sr.poison")
    done = await drain(gctx, p.id)
    assert done.status == "succeeded"
    s = await steps_by_key(gctx, p.id)
    assert {f"{ok_key}[0]", f"{ok_key}[1]"} <= set(s)


async def test_sr04_long_foreach_key_does_not_stall_the_engine(
    gctx: GCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version published before the compile bound: the foreach step fails
    (`foreach_key_too_long`) instead of truncating keys, and other runs keep progressing."""
    from app.workflows import compiler

    long_key = "f" + "x" * 63
    monkeypatch.setattr(compiler, "MAX_FOREACH_KEY_CHARS", 64)
    await publish(gctx, _poison(long_key))
    monkeypatch.undo()
    other = definition("sr.victim", [step("one", ADD, inputs={"x": 1})])
    await publish(gctx, other)
    p = await start(gctx, "sr.poison")
    await _passes(gctx, 2)  # src runs; the next pass expands the foreach
    victim = await start(gctx, "sr.victim", owner=gctx.other_id)
    await _passes(gctx, 4)
    done = await drain(gctx, victim.id, max_passes=10)
    assert done.status == "succeeded"
    s = await steps_by_key(gctx, p.id)
    assert len({k for k in s}) == len(s)
    assert (s[long_key].status, s[long_key].error_code) == ("failed", "foreach_key_too_long")


async def test_sr04_one_failing_run_cannot_abort_the_claim_pass(
    gctx: GCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any exception while advancing one run is contained in that run's savepoint: the run
    is backed off (`advance_failed`) and the other runs are still claimed in the same pass."""
    from sqlalchemy import select as sa_select

    from app.models.orch import OrchEvent, OrchTask

    await publish(gctx, _poison("fe"))
    await publish(gctx, definition("sr.victim", [step("one", ADD, inputs={"x": 1})]))
    p = await start(gctx, "sr.poison")
    await _passes(gctx, 1)  # src runs
    real = graph_store._expand_foreach

    async def boom(db, task, *a, **kw):  # type: ignore[no-untyped-def]
        if task.id == p.id:
            raise RuntimeError("poison")
        return await real(db, task, *a, **kw)

    monkeypatch.setattr(graph_store, "_expand_foreach", boom)
    victim = await start(gctx, "sr.victim", owner=gctx.other_id)
    done = await drain(gctx, victim.id, max_passes=10)
    assert done.status == "succeeded"
    async with gctx.maker() as db:
        ev = list(
            await db.scalars(
                sa_select(OrchEvent).where(
                    OrchEvent.task_id == p.id, OrchEvent.event == "advance_failed"
                )
            )
        )
        assert ev and ev[0].detail == {"error": "RuntimeError"}
        t = await db.get(OrchTask, p.id)
        assert t is not None and t.status in ("queued", "running")
    monkeypatch.undo()
    async with gctx.maker() as db:  # the back-off ends: the run then finishes normally
        await db.execute(
            OrchTask.__table__.update()
            .where(OrchTask.id == p.id)
            .values(next_run_at=datetime.now(UTC))
        )
        await db.commit()
    assert (await drain(gctx, p.id)).status == "succeeded"


# --- SR-05: the run owner can bypass the admin-only reconcile of an uncertain step ----------


async def test_sr05_owner_cannot_requeue_an_uncertain_step(gctx: GCtx) -> None:
    d = definition(
        "sr.unc",
        [step("act", "test.graph.nonidem_sleep", inputs={"seconds": 3}, timeout_seconds=1)],
    )
    await publish(gctx, d)
    task = await start(gctx, "sr.unc")
    for _ in range(10):
        if (await steps_by_key(gctx, task.id))["act"].status == "uncertain":
            break
        await _passes(gctx, 1)
    assert (await steps_by_key(gctx, task.id))["act"].status == "uncertain"
    owner = f"user:{gctx.user_id}"
    async with gctx.maker() as db:  # POST /runtime/runs/{id}/cancel (owner, not admin)
        await graph_store.cancel_run(db, task.id, actor=owner)
        await db.commit()
    refused = False
    try:
        async with gctx.maker() as db:  # POST /runtime/runs/{id}/retry (owner, not admin)
            await graph_store.retry_run(db, task.id, actor=owner)
            await db.commit()
    except TaskError:
        refused = True
    s = await steps_by_key(gctx, task.id)
    assert refused or s["act"].status == "uncertain", "the uncertain step was re-queued"


# --- SR-07: retention removes the executions a retryable run still needs --------------------


@pytest.mark.xfail(
    strict=True,
    reason="SR-07: purge_history deletes the succeeded executions of a failed (retryable) run; "
    "a later POST /retry then fails its re-queued steps with ref_not_found",
)
async def test_sr07_retention_keeps_executions_a_retry_needs(gctx: GCtx) -> None:
    d = definition(
        "sr.ret",
        [
            step("a", ADD, inputs={"x": 1}),
            step("b", "test.graph.fail", depends_on=["a"], input_refs={"x": "step:a.value"}),
        ],
    )
    await publish(gctx, d)
    task = await start(gctx, "sr.ret")
    done = await drain(gctx, task.id)
    assert done.status == "failed"
    later = datetime.now(UTC) + timedelta(days=gctx.settings.PLUGINS_EXECUTION_RETENTION_DAYS + 1)
    res = await purge_history(gctx.maker, gctx.settings, now=later, force=True)
    s = await steps_by_key(gctx, task.id)
    async with gctx.maker() as db:
        kept = await db.get(PluginExecution, s["a"].output["execution_id"])
    assert res.executions_deleted == 0 or kept is not None
    assert kept is not None, "the upstream output a retry of this run reads was deleted"
