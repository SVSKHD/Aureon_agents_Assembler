# ruff: noqa: F811  (the shared `gctx` fixture is imported, then requested by name)
"""Graph execution on the existing orch engine (app/orchestrator/graph_store.py) through the
real worker pass (`run_once`): parallelism, max_parallel, conditions, fan-out/fan-in, foreach
bounds, retries with backoff, uncertain steps, failure policies, budgets, python-only runtime
enforcement and trace completeness."""

from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.ai import Usage
from app.models.orch import OrchTask
from app.models.plugins import PluginExecution
from app.orchestrator import graph_store, task_store
from app.plugins import workflows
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
    tuned,
)

pytestmark = pytest.mark.db

SLEEP = "test.graph.sleep_echo"
ADD = "test.graph.add"


def _intervals(outs: list[dict[str, Any]]) -> list[tuple[float, float]]:
    return sorted((o["started"], o["ended"]) for o in outs)


def _max_overlap(iv: list[tuple[float, float]]) -> int:
    points = sorted([(a, 1) for a, _ in iv] + [(b, -1) for _, b in iv], key=lambda p: (p[0], p[1]))
    cur = best = 0
    for _, d in points:
        cur += d
        best = max(best, cur)
    return best


async def _run(
    ctx: GCtx, defn: dict[str, Any], inputs: dict[str, Any] | None = None, **kw: Any
) -> OrchTask:
    await publish(ctx, defn)
    task = await start(ctx, defn["id"], inputs=inputs)
    return await drain(ctx, task.id, **kw)


async def test_independent_steps_overlap_in_time(gctx: GCtx) -> None:
    fan = [
        step(f"s{i}", SLEEP, depends_on=["root"], inputs={"seconds": 1.0, "value": i})
        for i in range(3)
    ]
    d = definition(
        "t.parallel",
        [
            step("root", ADD, inputs={"x": 1}),
            *fan,
            step("join", ADD, depends_on=["s0", "s1", "s2"], inputs={"x": 0}),
        ],
        max_parallel=3,
    )
    t0 = time.monotonic()
    done = await _run(gctx, d)
    wall = time.monotonic() - t0
    assert done.status == "succeeded"
    steps = await steps_by_key(gctx, done.id)
    iv = _intervals([await exec_output(gctx, steps[f"s{i}"]) for i in range(3)])
    assert _max_overlap(iv) == 3  # all three ran at the same time
    span = max(b for _, b in iv) - min(a for a, _ in iv)
    assert span < 2.0, span  # sequential would be >= 3 s
    print(f"PARALLEL: 3 x 1.0 s sleeps, span {span:.2f} s, whole run {wall:.2f} s")
    assert steps["join"].started_at >= max(steps[f"s{i}"].finished_at for i in range(3))


async def test_max_parallel_is_honoured(gctx: GCtx) -> None:
    fan = [step(f"s{i}", SLEEP, inputs={"seconds": 0.6, "value": i}) for i in range(5)]
    done = await _run(gctx, definition("t.mp", fan, max_parallel=2))
    assert done.status == "succeeded"
    steps = await steps_by_key(gctx, done.id)
    iv = _intervals([await exec_output(gctx, steps[f"s{i}"]) for i in range(5)])
    assert _max_overlap(iv) == 2


async def test_global_parallel_cap_and_per_user_cap(gctx: GCtx) -> None:
    capped = tuned(gctx.settings, ORCH_GRAPH_MAX_PARALLEL=1, ORCH_TASK_MAX_RUNNING_PER_USER=1)
    fan = [step(f"s{i}", SLEEP, inputs={"seconds": 0.4, "value": i}) for i in range(3)]
    await publish(gctx, definition("t.cap", fan))
    a = await start(gctx, "t.cap")
    b = await start(gctx, "t.cap")
    from app.workers.orchestrator import run_once

    for _ in range(80):
        ran = await run_once(gctx.maker, capped, worker_id="w1", freefall=None)
        async with gctx.maker() as db:
            st = [(await db.get(OrchTask, x.id, populate_existing=True)).status for x in (a, b)]
        if all(s == "succeeded" for s in st):
            break
        if not ran:
            await asyncio.sleep(0.25)
    outs = []
    for t in (a, b):
        steps = await steps_by_key(gctx, t.id)
        outs += [await exec_output(gctx, steps[f"s{i}"]) for i in range(3)]
    assert _max_overlap(_intervals(outs)) == 1  # one step of one run at a time


async def test_conditions_skip_deterministically(gctx: GCtx) -> None:
    gt = {"op": "gt", "args": [{"ref": "step:a.value"}, 5]}
    d = definition(
        "t.cond",
        [
            step("a", ADD, inputs={"x": 3}),
            step("big", ADD, depends_on=["a"], when=gt, inputs={"x": 1}),
            step("small", ADD, depends_on=["a"], when={"op": "not", "args": [gt]}, inputs={"x": 2}),
            step("after_big", ADD, depends_on=["big"], inputs={"x": 1}),
            step(
                "either",
                ADD,
                depends_on=["big", "small"],
                trigger_rule="none_failed",
                inputs={"x": {"$first": ["step:big.value", "step:small.value"]}},
            ),
            step(
                "bad",
                ADD,
                depends_on=["a"],
                inputs={"x": 1},
                when={"op": "gt", "args": [{"ref": "step:a.value"}, "five"]},
            ),
            step("flag", ADD, inputs={"x": 1}, when={"op": "eq", "args": [{"input": "go"}, True]}),
        ],
        inputs={"go": {"type": "boolean", "default": False}},
    )
    done = await _run(gctx, d)
    assert done.status == "succeeded"
    s = await steps_by_key(gctx, done.id)
    assert (s["big"].status, s["big"].skip_reason) == ("skipped", "condition_false")
    assert s["small"].status == "succeeded"
    assert (s["after_big"].status, s["after_big"].skip_reason) == ("skipped", "upstream_skipped")
    assert s["either"].status == "succeeded"
    assert (await exec_output(gctx, s["either"]))["value"] == 2  # took small's output
    assert (s["bad"].status, s["bad"].skip_reason) == ("skipped", "condition_error")
    assert (s["flag"].status, s["flag"].skip_reason) == ("skipped", "condition_false")
    # a run input flips the branch: same version, different inputs
    t2 = await start(gctx, "t.cond", inputs={"go": True})
    s2 = await steps_by_key(gctx, (await drain(gctx, t2.id)).id)
    assert s2["flag"].status == "succeeded"
    skipped = await events(gctx, done.id, "step_skipped")
    assert {e.detail["reason"] for e in skipped} == {
        "condition_false",
        "upstream_skipped",
        "condition_error",
    }


async def test_foreach_fan_out_and_fan_in(gctx: GCtx) -> None:
    d = definition(
        "t.fe",
        [
            step("src", "test.graph.items", inputs={"n": 4}),
            step(
                "each",
                ADD,
                depends_on=["src"],
                foreach={"items": "step:src.items", "max_items": 8},
                inputs={"x": {"$item": ""}, "y": 10},
            ),
            step(
                "sum",
                "test.graph.total",
                depends_on=["each"],
                input_refs={"values": "step:each.value"},
            ),
        ],
        max_parallel=4,
    )
    done = await _run(gctx, d)
    assert done.status == "succeeded"
    s = await steps_by_key(gctx, done.id)
    children = [v for k, v in s.items() if k.startswith("each[")]
    assert len(children) == 4 and all(c.parent_step_id == s["each"].id for c in children)
    assert sorted(c.iteration_index for c in children) == [0, 1, 2, 3]
    assert (await exec_output(gctx, s["sum"]))["value"] == sum(i + 10 for i in range(1, 5))
    assert s["each"].output["count"] == 4 and s["each"].output["succeeded"] == 4


async def test_foreach_runtime_bound_and_empty(gctx: GCtx) -> None:
    d = definition(
        "t.fe2",
        [
            step("src", "test.graph.items", inputs={"n": 5}),
            step(
                "each",
                ADD,
                depends_on=["src"],
                foreach={"items": "step:src.items", "max_items": 3},
                inputs={"x": {"$item": ""}},
            ),
        ],
    )
    done = await _run(gctx, d)
    s = await steps_by_key(gctx, done.id)
    assert done.status == "failed" and s["each"].error_code == "foreach_too_many_items"
    assert not [k for k in s if k.startswith("each[")]  # nothing expanded beyond the bound
    empty = definition(
        "t.fe3",
        [
            step("src", "test.graph.items", inputs={"n": 0}),
            step(
                "each",
                ADD,
                depends_on=["src"],
                foreach={"items": "step:src.items", "max_items": 3},
                inputs={"x": {"$item": ""}},
            ),
            step("after", ADD, depends_on=["each"], inputs={"x": 1}),
        ],
    )
    done = await _run(gctx, empty)
    s = await steps_by_key(gctx, done.id)
    assert done.status == "succeeded" and s["each"].output["count"] == 0
    assert s["after"].status == "succeeded"


async def test_retry_with_capped_exponential_backoff(gctx: GCtx) -> None:
    d = definition(
        "t.retry",
        [
            step(
                "f",
                "test.graph.flaky",
                inputs={"key": uuid.uuid4().hex, "fail_times": 3},
                retry={"max_attempts": 4, "backoff_seconds": 1, "max_backoff_seconds": 2},
            ),
        ],
    )
    done = await _run(gctx, d)
    assert done.status == "succeeded"
    s = (await steps_by_key(gctx, done.id))["f"]
    assert s.attempt == 4 and s.fence == 4
    retries = await events(gctx, done.id, "step_retry")
    assert [e.detail["delay_seconds"] for e in retries] == [1, 2, 2]  # 1, 2, min(4, cap 2)
    claimed = await events(gctx, done.id, "step_claimed")
    gaps = [(b.created_at - a.created_at).total_seconds() for a, b in itertools.pairwise(claimed)]
    assert all(g >= 0.9 for g in gaps), gaps
    async with gctx.maker() as db:
        execs = await db.scalar(
            select(func.count()).select_from(PluginExecution).where(PluginExecution.step_id == s.id)
        )
    assert execs == 4  # one execution per fenced attempt, never a replay of the failed one


async def test_global_backoff_cap(gctx: GCtx) -> None:
    capped = tuned(gctx.settings, ORCH_RETRY_MAX_BACKOFF_SECONDS=1)
    d = definition(
        "t.retry2",
        [
            step(
                "f",
                "test.graph.flaky",
                inputs={"key": uuid.uuid4().hex, "fail_times": 2},
                retry={"max_attempts": 3, "backoff_seconds": 30},
            ),
        ],
    )
    done = await _run(gctx, d, settings=capped)
    assert done.status == "succeeded"
    assert [e.detail["delay_seconds"] for e in await events(gctx, done.id, "step_retry")] == [1, 1]


async def test_failure_policies(gctx: GCtx) -> None:
    d = definition(
        "t.fail",
        [
            step("ok_slow", SLEEP, inputs={"seconds": 0.5}),
            step("boom", "test.graph.fail", inputs={"x": 1}, on_failure="continue"),
            step("after_boom", ADD, depends_on=["boom"], inputs={"x": 1}),
            step("cleanup", ADD, depends_on=["boom"], trigger_rule="all_done", inputs={"x": 1}),
            step("after_ok", ADD, depends_on=["ok_slow"], inputs={"x": 1}),
        ],
    )
    done = await _run(gctx, d)
    s = await steps_by_key(gctx, done.id)
    assert s["boom"].status == "failed" and s["boom"].error_code == "plugin_plugin_error"
    assert (s["after_boom"].status, s["after_boom"].skip_reason) == ("skipped", "upstream_failed")
    assert s["cleanup"].status == "succeeded" and s["after_ok"].status == "succeeded"
    assert done.status == "succeeded"  # `continue`: a tolerated failure
    closed = (await events(gctx, done.id, "succeeded"))[-1]
    assert closed.detail["failed_steps"] == ["boom"] and closed.detail["tolerated_failures"] == 1

    fail_run = definition(
        "t.fail2",
        [
            step("slow", SLEEP, inputs={"seconds": 1.5}),
            step("boom", "test.graph.fail", inputs={"x": 1}),
            step("later", ADD, depends_on=["slow"], inputs={"x": 1}),
        ],
    )
    done = await _run(gctx, fail_run)
    s = await steps_by_key(gctx, done.id)
    assert done.status == "failed" and done.cancel_reason == "step_failed"
    assert s["boom"].status == "failed"
    assert s["later"].status == "cancelled"  # pending -> cancelled at once
    assert s["slow"].status in ("cancelled", "succeeded")  # running: asked to stop
    prop = await events(gctx, done.id, "cancel_propagated")
    assert prop and prop[0].detail["failed_step"] == "boom"


async def test_non_idempotent_unknown_outcome_is_uncertain_and_blocks(gctx: GCtx) -> None:
    d = definition(
        "t.unc",
        [
            step("act", "test.graph.nonidem_sleep", inputs={"seconds": 3}, timeout_seconds=1),
            step("next", ADD, depends_on=["act"], inputs={"x": 1}),
            step("free", ADD, inputs={"x": 1}),
        ],
    )
    await publish(gctx, d)
    task = await start(gctx, "t.unc")
    for _ in range(8):
        from app.workers.orchestrator import run_once

        await run_once(gctx.maker, gctx.settings, worker_id="w1", freefall=None)
    s = await steps_by_key(gctx, task.id)
    assert s["act"].status == "uncertain" and s["act"].error_code == "outcome_unknown"
    assert s["next"].status == "pending" and s["free"].status == "succeeded"
    async with gctx.maker() as db:
        assert (await db.get(OrchTask, task.id)).status == "queued"  # blocked, not finished
    assert await events(gctx, task.id, "step_uncertain")
    # an operator decides: the action did happen
    async with gctx.maker() as db:
        await graph_store.reconcile_step(db, task.id, s["act"].id, decision="done", actor="admin")
        await db.commit()
    done = await drain(gctx, task.id)
    s = await steps_by_key(gctx, task.id)
    assert done.status == "succeeded" and s["next"].status == "succeeded"
    assert await events(gctx, task.id, "step_reconciled")


async def test_reconcile_not_done_requeues(gctx: GCtx) -> None:
    d = definition(
        "t.unc2",
        [
            step("act", "test.graph.nonidem_sleep", inputs={"seconds": 2}, timeout_seconds=1),
        ],
    )
    await publish(gctx, d)
    task = await start(gctx, "t.unc2")
    for _ in range(10):
        s = await steps_by_key(gctx, task.id)
        if s["act"].status == "uncertain":
            break
        from app.workers.orchestrator import run_once

        await run_once(gctx.maker, gctx.settings, worker_id="w1", freefall=None)
    assert s["act"].status == "uncertain"
    async with gctx.maker() as db:
        await graph_store.reconcile_step(
            db, task.id, s["act"].id, decision="not_done", actor="admin"
        )
        await db.commit()
    s = await steps_by_key(gctx, task.id)
    assert s["act"].status == "pending" and s["act"].max_attempts == 2
    with pytest.raises(task_store.TaskError):
        async with gctx.maker() as db:
            await graph_store.reconcile_step(
                db, task.id, s["act"].id, decision="done", actor="admin"
            )


async def test_cancel_propagates_to_running_steps(gctx: GCtx) -> None:
    d = definition(
        "t.cancel",
        [
            step("long", SLEEP, inputs={"seconds": 20}),
            step("later", ADD, depends_on=["long"], inputs={"x": 1}),
        ],
    )
    await publish(gctx, d)
    task = await start(gctx, "t.cancel")
    from app.workers.orchestrator import run_once

    worker = asyncio.create_task(run_once(gctx.maker, gctx.settings, worker_id="w1", freefall=None))
    await asyncio.sleep(1.0)
    t0 = time.monotonic()
    async with gctx.maker() as db:
        await task_store.cancel_task(db, task.id, actor="user:x")  # the existing API entry point
        await db.commit()
    await asyncio.wait_for(worker, 30)
    took = time.monotonic() - t0
    async with gctx.maker() as db:
        done = await db.get(OrchTask, task.id)
        execs = list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == task.id))
        )
    s = await steps_by_key(gctx, task.id)
    assert done.status == "cancelled" and done.cancel_reason == "cancelled_by_user"
    assert s["long"].status == "cancelled" and s["later"].status == "cancelled"
    assert [e.status for e in execs] == ["cancelled"]
    assert took < 10, took  # heartbeat poll + grace, not the 20 s sleep
    print(f"CANCEL: running step stopped {took:.2f} s after the request")
    assert await events(gctx, task.id, "cancel_propagated")


async def test_pause_and_resume(gctx: GCtx) -> None:
    await publish(
        gctx,
        definition(
            "t.pause",
            [step("a", ADD, inputs={"x": 1}), step("b", ADD, depends_on=["a"], inputs={"x": 1})],
        ),
    )
    task = await start(gctx, "t.pause")
    async with gctx.maker() as db:
        await task_store.pause_task(db, task.id, actor="user:x")
        await db.commit()
    from app.workers.orchestrator import run_once

    for _ in range(3):
        await run_once(gctx.maker, gctx.settings, worker_id="w1", freefall=None)
    assert {s.status for s in (await steps_by_key(gctx, task.id)).values()} == {"pending"}
    async with gctx.maker() as db:
        await task_store.resume_task(db, task.id, actor="user:x")
        await db.commit()
    done = await drain(gctx, task.id)
    assert done.status == "succeeded"
    assert [e.event for e in await events(gctx, task.id) if e.event.startswith("run_")] == [
        "run_paused",
        "run_resumed",
    ]


async def _cancelled_while_paused(gctx: GCtx, wf: str) -> OrchTask:
    await publish(
        gctx,
        definition(
            wf,
            [step("a", ADD, inputs={"x": 1}), step("b", ADD, depends_on=["a"], inputs={"x": 1})],
        ),
    )
    task = await start(gctx, wf)
    async with gctx.maker() as db:
        await graph_store.pause_run(db, task.id, actor="user:x")
        await graph_store.cancel_run(db, task.id, actor="user:x")
        await db.commit()
    done = await drain(gctx, task.id)
    assert done.status == "cancelled" and done.paused
    return done


async def test_retry_of_a_paused_then_cancelled_run_runs_by_default(gctx: GCtx) -> None:
    """F-1: the pause flag is not inherited by a retry; the retried run runs at once."""
    done = await _cancelled_while_paused(gctx, "t.f1.default")
    async with gctx.maker() as db:
        t = await graph_store.retry_run(db, done.id, actor="user:x")
        assert t.status == "queued" and t.paused is False
        await db.commit()
    again = await drain(gctx, done.id)  # no Resume needed
    assert again.status == "succeeded" and again.paused is False
    ev = (await events(gctx, done.id, "run_retry_requested"))[0].detail
    assert ev["paused"] is False and ev["was_paused"] is True
    assert not await events(gctx, done.id, "run_resumed")


async def test_retry_can_ask_to_stay_paused(gctx: GCtx) -> None:
    """F-1: paused=True re-queues the run paused; it waits for an explicit Resume."""
    from app.workers.orchestrator import run_once

    done = await _cancelled_while_paused(gctx, "t.f1.paused")
    async with gctx.maker() as db:
        await graph_store.retry_run(db, done.id, actor="user:x", paused=True)
        await db.commit()
    for _ in range(3):
        await run_once(gctx.maker, gctx.settings, worker_id="w1", freefall=None)
    async with gctx.maker() as db:
        held = await db.get(OrchTask, done.id, populate_existing=True)
        assert held is not None and held.status == "queued" and held.paused is True
    assert {s.status for s in (await steps_by_key(gctx, done.id)).values()} == {"pending"}
    ev = (await events(gctx, done.id, "run_retry_requested"))[0].detail
    assert ev["paused"] is True and ev["was_paused"] is True
    async with gctx.maker() as db:
        await graph_store.resume_run(db, done.id, actor="user:x")
        await db.commit()
    assert (await drain(gctx, done.id)).status == "succeeded"


async def test_retry_of_an_unpaused_run_can_start_paused(gctx: GCtx) -> None:
    """F-1: the requested state wins in both directions."""
    await publish(gctx, definition("t.f1.fail", [step("f", "test.graph.flaky",
                  inputs={"key": uuid.uuid4().hex, "fail_times": 1})]))  # fmt: skip
    task = await start(gctx, "t.f1.fail")
    failed = await drain(gctx, task.id)
    assert failed.status == "failed" and not failed.paused
    async with gctx.maker() as db:
        t = await graph_store.retry_run(db, failed.id, actor="user:x", paused=True)
        assert t.paused is True
        await db.commit()
    ev = (await events(gctx, failed.id, "run_retry_requested"))[0].detail
    assert ev["paused"] is True and ev["was_paused"] is False


async def test_partial_retry_keeps_succeeded_outputs(gctx: GCtx) -> None:
    key = uuid.uuid4().hex
    d = definition(
        "t.partial",
        [
            step("a", ADD, inputs={"x": 1}),
            step("b", ADD, depends_on=["a"], input_refs={"x": "step:a.value"}),
            step(
                "flaky", "test.graph.flaky", depends_on=["a"], inputs={"key": key, "fail_times": 1}
            ),
            step("after", ADD, depends_on=["flaky", "b"], input_refs={"x": "step:flaky.value"}),
            step("side", ADD, depends_on=["a"], inputs={"x": 5}, when={"op": "eq", "args": [1, 2]}),
        ],
    )
    done = await _run(gctx, d)
    assert done.status == "failed"
    before = await steps_by_key(gctx, done.id)
    assert before["flaky"].status == "failed" and before["after"].status in ("skipped", "cancelled")
    async with gctx.maker() as db:
        n_before = await db.scalar(
            select(func.count())
            .select_from(PluginExecution)
            .where(PluginExecution.run_id == done.id)
        )
        await graph_store.retry_run(db, done.id, actor="user:x")
        await db.commit()
    again = await drain(gctx, done.id)
    after = await steps_by_key(gctx, done.id)
    assert again.status == "succeeded"
    for k in ("a", "b"):  # not re-run: same execution, same output
        assert after[k].output["execution_id"] == before[k].output["execution_id"]
    assert after["side"].status == "skipped" and after["side"].skip_reason == "condition_false"
    assert after["flaky"].fence == before["flaky"].fence + 1
    async with gctx.maker() as db:
        n_after = await db.scalar(
            select(func.count())
            .select_from(PluginExecution)
            .where(PluginExecution.run_id == done.id)
        )
    assert n_after - n_before == 2  # flaky + after only
    assert (await events(gctx, done.id, "run_retry_requested"))[0].detail["steps"] == [
        "after",
        "flaky",
    ]


async def test_budget_max_steps_and_wall(gctx: GCtx) -> None:
    d = definition(
        "t.budget",
        [step(f"s{i}", ADD, inputs={"x": i}) for i in range(3)],
        budget={"max_steps": 2},
        max_parallel=1,
    )
    done = await _run(gctx, d)
    s = await steps_by_key(gctx, done.id)
    assert done.status == "failed" and done.cancel_reason == "budget_exhausted"
    assert sorted(v.status for v in s.values()) == ["cancelled", "succeeded", "succeeded"]
    ev = await events(gctx, done.id, "budget_exhausted")
    assert ev[0].detail["budget"] == "max_steps"
    wall = definition(
        "t.wall",
        [
            step("long", SLEEP, inputs={"seconds": 3}),
            step("next", ADD, depends_on=["long"], inputs={"x": 1}),
        ],
        budget={"max_wall_seconds": 1},
    )
    done = await _run(gctx, wall)
    assert done.status == "failed" and done.cancel_reason == "budget_exhausted"
    assert (await events(gctx, done.id, "budget_exhausted"))[0].detail[
        "budget"
    ] == "max_wall_seconds"


async def test_python_only_runtime_refuses_model_calls(gctx: GCtx) -> None:
    d = definition(
        "t.po",
        [
            step(
                "ai",
                "test.graph.model_call",
                inputs={"x": 1},
                retry={"max_attempts": 3, "backoff_seconds": 0},
            )
        ],
    )
    done = await _run(gctx, d)
    s = (await steps_by_key(gctx, done.id))["ai"]
    assert done.status == "failed" and s.error_code == "python_only_model_call"
    assert s.attempt == 1  # a policy violation is final: never retried
    assert (await events(gctx, done.id, "policy_violation"))[0].detail[
        "code"
    ] == "python_only_model_call"
    async with gctx.maker() as db:
        assert await db.scalar(select(func.count()).select_from(Usage)) == 0
    # the same plugin in a run that is not python-only reaches the (absent) model call path
    d2 = {**d, "id": "t.po2", "python_only": False}
    done2 = await _run(gctx, d2)
    assert (await steps_by_key(gctx, done2.id))["ai"].status == "succeeded"


async def test_traces_are_complete_and_linked(gctx: GCtx) -> None:
    d = definition(
        "t.trace",
        [
            step("a", ADD, inputs={"x": 1}),
            step("b", ADD, depends_on=["a"], input_refs={"x": "step:a.value"}),
            step("c", ADD, depends_on=["a"], when={"op": "eq", "args": [1, 0]}, inputs={"x": 1}),
        ],
    )
    done = await _run(gctx, d)
    evs = await events(gctx, done.id)
    uuids = {e.event_uuid for e in evs}
    assert all(e.parent_event_uuid in uuids for e in evs if e.parent_event_uuid is not None)
    assert sum(1 for e in evs if e.parent_event_uuid is None) == 1  # one root: `created`
    assert all(e.correlation_id == done.correlation_id for e in evs)
    names = [e.event for e in evs]
    for needed in (
        "created",
        "step_ready",
        "step_claimed",
        "plugin_execution_started",
        "plugin_execution_finished",
        "step_succeeded",
        "step_skipped",
        "succeeded",
    ):
        assert needed in names, needed
    claimed = [e for e in evs if e.event == "step_claimed"]
    assert all(e.detail["fence"] >= 1 and e.plugin_id == ADD for e in claimed)
    async with gctx.maker() as db:
        execs = list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == done.id))
        )
    assert {x.fence for x in execs} == {1} and all(
        x.idempotency_key.startswith("graph-") for x in execs
    )
    assert all(x.worker_id == "w1" and x.queued_at is not None and x.queue_ms >= 0 for x in execs)


async def test_sequential_engine_ignores_graph_runs(gctx: GCtx) -> None:
    """A graph run is never claimed by the Phase 1/2 claim path, and vice versa."""
    await publish(gctx, definition("t.iso", [step("a", ADD, inputs={"x": 1})]))
    task = await start(gctx, "t.iso")
    from app.services.approvals import ApprovalGate

    async with gctx.maker() as db:
        claims = await task_store.claim_due(
            db, worker_id="w1", settings=gctx.settings, gate=ApprovalGate(gctx.maker, gctx.settings)
        )
        await db.commit()
    assert claims == []
    async with gctx.maker() as db:
        assert (await db.get(OrchTask, task.id)).status == "queued"


async def test_run_inputs_are_validated(gctx: GCtx) -> None:
    await publish(
        gctx,
        definition(
            "t.in",
            [step("a", ADD, inputs={"x": {"$input": "n"}})],
            inputs={"n": {"type": "integer"}},
        ),
    )
    for bad, code in (
        ({}, "missing_input"),
        ({"n": "1"}, "invalid_inputs"),
        ({"n": 1, "m": 2}, "unknown_input"),
    ):
        with pytest.raises(task_store.TaskError) as err:
            await start(gctx, "t.in", inputs=bad)
        assert err.value.code == code
    done = await drain(gctx, (await start(gctx, "t.in", inputs={"n": 41})).id)
    assert (await exec_output(gctx, (await steps_by_key(gctx, done.id))["a"]))["value"] == 41


async def test_idempotent_run_creation_and_version_storage(gctx: GCtx) -> None:
    row = await publish(gctx, definition("t.idem", [step("a", ADD, inputs={"x": 1})]))
    assert row.schema_version == 2 and row.plan and len(row.plan_sha256) == 64
    again = await publish(gctx, definition("t.idem", [step("a", ADD, inputs={"x": 1})]))
    assert again.id == row.id
    a = await start(gctx, "t.idem", key="same-key-1")
    b = await start(gctx, "t.idem", key="same-key-1")
    assert a.id == b.id and a.engine == "graph" and a.plan_sha256 == row.plan_sha256
    async with gctx.maker() as db:
        v = await workflows.get_version(db, "t.idem", 1)
        assert v is not None and v.plan["levels"] == [["a"]]
