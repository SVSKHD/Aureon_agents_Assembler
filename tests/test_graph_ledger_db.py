# ruff: noqa: F811  (the shared `gctx` fixture is imported, then requested by name)
"""The side-effect idempotency ledger (app/orchestrator/side_effects.py) and its use by graph
steps (`PluginContext.side_effect_once` / `record_side_effect`, uncertain steps, operator
reconciliation)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.orchestrator import graph_store
from app.orchestrator import side_effects as ledger
from tests.graph_kit import (
    GCtx,
    definition,
    drain,
    events,
    gctx,  # noqa: F401  (fixture)
    publish,
    start,
    step,
    steps_by_key,
)

pytestmark = pytest.mark.db

ADD = "test.graph.add"


def _key() -> str:
    return f"test:{uuid.uuid4().hex}"


async def test_ledger_commit_then_reuse(gctx: GCtx) -> None:
    key = _key()
    async with gctx.maker() as db:
        b = await ledger.begin(db, key, kind="internal_write", target="t", fence=1)
        assert b.decision == "proceed"
        again = await ledger.begin(db, key, kind="internal_write", fence=1)
        assert again.decision == "proceed"  # the same attempt re-entering
        assert await ledger.commit(db, key, fence=1, result={"ref": "r-1"})
        assert not await ledger.commit(db, key, fence=1)  # not pending any more
        reuse = await ledger.begin(db, key, kind="internal_write", fence=2)
        assert reuse.decision == "reuse" and reuse.result == {"ref": "r-1"}
        await db.commit()
        row = await ledger.lookup(db, key)
        assert row is not None and row.status == "committed" and row.fence == 1


async def test_ledger_stale_fence_cannot_commit_or_act(gctx: GCtx) -> None:
    key = _key()
    async with gctx.maker() as db:
        await ledger.begin(db, key, kind="external_write", fence=3)
        older = await ledger.begin(db, key, kind="external_write", fence=2)
        assert older.decision == "blocked"  # a newer fence owns it
        assert not await ledger.commit(db, key, fence=2)
        assert not await ledger.abort(db, key, fence=2)
        assert await ledger.commit(db, key, fence=3)
        await db.commit()


async def test_ledger_dead_attempt_is_uncertain_until_reconciled(gctx: GCtx) -> None:
    key = _key()
    async with gctx.maker() as db:
        await ledger.begin(db, key, kind="external_write", fence=1)
        # fence 1 died without commit/abort: whether the effect happened is unknown
        b = await ledger.begin(db, key, kind="external_write", fence=2)
        assert b.decision == "blocked" and b.status == "uncertain"
        assert (await ledger.begin(db, key, kind="external_write", fence=3)).decision == "blocked"
        await ledger.reconcile(db, key, decision="not_done")
        b = await ledger.begin(db, key, kind="external_write", fence=4)
        assert b.decision == "proceed"
        assert await ledger.commit(db, key, fence=4, result={"ok": True})
        with pytest.raises(ledger.LedgerError) as err:
            await ledger.reconcile(db, key, decision="done")
        assert err.value.code == "not_uncertain"
        await db.commit()


async def test_ledger_reconciled_done_is_reused(gctx: GCtx) -> None:
    key = _key()
    async with gctx.maker() as db:
        await ledger.begin(db, key, kind="external_write", fence=1)
        assert await ledger.mark_uncertain(db, key, fence=1)
        await ledger.reconcile(db, key, decision="done", result={"ticket": 7})
        b = await ledger.begin(db, key, kind="external_write", fence=2)
        assert b.decision == "reuse" and b.result == {"ticket": 7}
        await db.commit()


async def test_ledger_takeover_and_abort(gctx: GCtx) -> None:
    key = _key()
    async with gctx.maker() as db:
        await ledger.begin(db, key, kind="artifact", fence=1)
        # an atomic effect: the missing commit proves it did not happen
        b = await ledger.begin(db, key, kind="artifact", fence=2, takeover=True)
        assert b.decision == "proceed" and b.fence == 2
        assert await ledger.abort(db, key, fence=2)
        assert (await ledger.begin(db, key, kind="artifact", fence=3)).decision == "proceed"
        await db.commit()


async def test_ledger_rejects_bad_kind_and_key(gctx: GCtx) -> None:
    async with gctx.maker() as db:
        with pytest.raises(ledger.LedgerError) as err:
            await ledger.begin(db, _key(), kind="anything", fence=1)
        assert err.value.code == "invalid_kind"
        with pytest.raises(ledger.LedgerError) as err:
            await ledger.begin(db, "x" * 201, kind="artifact", fence=1)
        assert err.value.code == "invalid_key"


# --- through graph steps -------------------------------------------------------------------


async def test_side_effect_once_commits_one_entry(gctx: GCtx, tmp_path: Path) -> None:
    f = tmp_path / "effects.txt"
    defn = definition(
        "g.fx.once",
        [step("fx", "test.graph.effect_once", inputs={"effect_file": str(f), "label": "one"})],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"
    assert f.read_text().splitlines() == ["one"]
    async with gctx.maker() as db:
        rows = await ledger.for_task(db, task.id)
    assert [(r.status, r.kind) for r in rows] == [("committed", "internal_write")]
    assert rows[0].idempotency_key == ledger.step_key(task.id, "fx", "fx:once")
    assert rows[0].step_id == (await steps_by_key(gctx, task.id))["fx"].id
    recorded = await events(gctx, task.id, "side_effect_recorded")
    assert [e.detail["status"] for e in recorded] == ["committed"]
    assert "key" not in recorded[0].detail  # only a digest of the key is traced


def test_record_side_effect_is_ledgered_in_graph_steps() -> None:
    """PluginContext.record_side_effect(kind, key=...) inside a graph step goes to the step
    services (a committed ledger entry); other calls keep the Phase 2 trace-only meaning."""
    from app.plugins.contract import STEP_SERVICES, PluginContext

    recorded: list[tuple[str, str, str]] = []

    class Fake:
        last_checkpoint = None

        def record(self, kind: str, name: str, target: str) -> None:
            recorded.append((kind, name, target))

    ctx = PluginContext(uuid.uuid4(), uuid.uuid4(), "p@1.0.0")
    ctx.record_side_effect("internal_write", key="k0")  # no services bound: trace only
    token = STEP_SERVICES.set(Fake())
    try:
        ctx.record_side_effect("internal_write", key="k1", target="table:x")
        ctx.record_side_effect("noted", key="k2")  # not a ledger kind
        ctx.record_side_effect("artifact", target="no-key")  # no key
    finally:
        STEP_SERVICES.reset(token)
    assert recorded == [("internal_write", "k1", "table:x")]
    assert len(ctx.side_effects) == 4


async def test_crash_mid_effect_is_uncertain_and_blocks_dependents(
    gctx: GCtx, tmp_path: Path
) -> None:
    f = tmp_path / "effects.txt"
    defn = definition(
        "g.fx.crash",
        [
            step("fx", "test.graph.effect_crash", inputs={"effect_file": str(f), "label": "a"}),
            step("after", ADD, depends_on=["fx"], inputs={"x": 1}),
            step("free", ADD, inputs={"x": 2}),
        ],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    await drain(gctx, task.id, until=("queued", "succeeded", "failed"), max_passes=3)
    for _ in range(6):  # let the independent step finish too
        await drain(gctx, task.id, until=("queued", "succeeded", "failed"), max_passes=1)
    s = await steps_by_key(gctx, task.id)
    assert s["fx"].status == "uncertain" and s["fx"].attempt == 1
    assert s["after"].status == "pending"  # blocked, not run, not skipped
    assert s["free"].status == "succeeded"
    async with gctx.maker() as db:
        rows = await ledger.for_task(db, task.id)
        t = await db.get(graph_store.OrchTask, task.id, populate_existing=True)
    assert [r.status for r in rows] == ["uncertain"]
    assert t is not None and t.status not in ("succeeded", "failed", "cancelled")
    assert f.read_text().splitlines() == ["a"]  # acted once, never retried blindly

    # the operator checked: it did happen -> the step succeeds, the dependent runs
    async with gctx.maker() as db:
        await graph_store.reconcile_step(
            db, task.id, s["fx"].id, decision="done", actor="user:operator"
        )
        await db.commit()
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"
    s = await steps_by_key(gctx, task.id)
    assert s["after"].status == "succeeded"
    async with gctx.maker() as db:
        rows = await ledger.for_task(db, task.id)
    assert [r.status for r in rows] == ["reconciled_done"]
    assert f.read_text().splitlines() == ["a"]
    assert await events(gctx, task.id, "step_reconciled")


async def test_reconcile_not_done_requeues_the_step(gctx: GCtx, tmp_path: Path) -> None:
    f = tmp_path / "effects.txt"
    defn = definition(
        "g.fx.notdone",
        [step("fx", "test.graph.effect_crash", inputs={"effect_file": str(f), "label": "b"})],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    await drain(gctx, task.id, until=("queued",), max_passes=5)
    s = await steps_by_key(gctx, task.id)
    assert s["fx"].status == "uncertain"
    async with gctx.maker() as db:
        with pytest.raises(graph_store.TaskError):
            await graph_store.reconcile_step(
                db, task.id, uuid.uuid4(), decision="done", actor="user:operator"
            )
        await graph_store.reconcile_step(
            db, task.id, s["fx"].id, decision="not_done", actor="user:operator"
        )
        await db.commit()
    s = await steps_by_key(gctx, task.id)
    assert s["fx"].status == "pending" and s["fx"].max_attempts >= 2
    # it crashes mid-effect again: uncertain again, with a second line in the file
    for _ in range(4):
        await drain(gctx, task.id, until=("queued",), max_passes=1)
    s = await steps_by_key(gctx, task.id)
    assert s["fx"].status == "uncertain" and s["fx"].attempt == 2
    assert f.read_text().splitlines() == ["b", "b"]


async def test_cancelling_a_run_with_an_uncertain_step_finishes_it(
    gctx: GCtx, tmp_path: Path
) -> None:
    f = tmp_path / "effects.txt"
    defn = definition(
        "g.fx.cancel",
        [step("fx", "test.graph.effect_crash", inputs={"effect_file": str(f)})],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    await drain(gctx, task.id, until=("queued",), max_passes=5)
    async with gctx.maker() as db:
        t = await graph_store.cancel_run(db, task.id, actor="user:owner")
        await db.commit()
    assert t.status == "cancelled"
    s = await steps_by_key(gctx, task.id)
    assert s["fx"].status == "uncertain"  # still awaiting reconciliation
