"""Phase 3 graph demonstrations (app/plugins/demos.py, schema_version 2) on the REAL built-in
catalogue through the ordinary worker pass, inside `forbid_model_calls()`:

A. demo.products_parallel: parallel comparisons after a shared preparation chain.
B. demo.flights_conditional: `when` branches chosen by run inputs and by data, `$first`.
C. demo.trading_research: historical candles only (fixture CSV), parallel research steps.

Expected results are computed here from the fixture files, never copied from plugin output.
Every run must make zero model calls, write zero ai.usage rows, persist its artifact through
the side-effect ledger, and leave a complete trace (every event linked to the run)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.attribution import ai_usage_for, forbid_model_calls
from app.core.config import Settings
from app.models.ai import Artifact, Usage
from app.models.auth import User
from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.models.plugins import PluginExecution
from app.orchestrator import side_effects as ledger
from app.plugins import catalogue, demos, workflows
from tests import test_plugins_kit as kit
from tests.graph_kit import tuned

pytestmark = pytest.mark.db

FIX = Path(__file__).parent / "fixtures" / "plugins"
PRODUCTS_CSV = (FIX / "products.csv").read_text()
FLIGHTS_JSON = (FIX / "flights.json").read_text()
CANDLES_CSV = (FIX / "candles.csv").read_text()
CONTENT = {
    demos.PRODUCTS_V2: PRODUCTS_CSV,
    demos.FLIGHTS_V2: FLIGHTS_JSON,
    demos.TRADING_V2: CANDLES_CSV,
}
FINAL = ("succeeded", "failed", "cancelled")


class DCtx:
    def __init__(self, maker: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self.maker = maker
        self.settings = settings
        self.user_id: uuid.UUID = uuid.uuid4()


@pytest.fixture
async def dctx(db_clean: str, settings: Settings) -> AsyncIterator[DCtx]:
    from app.auth.security import hash_password
    from app.plugins import registry

    engine = create_async_engine(db_clean, pool_size=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    catalogue.install(None)  # the real built-in catalogue
    ctx = DCtx(maker, tuned(settings))
    async with maker() as db, db.begin():
        u = User(email="user@test.local", password_hash=hash_password(kit.PASSWORD), role_id=2)
        db.add(u)
        await db.flush()
        ctx.user_id = u.id
    async with maker() as db:
        await registry.sync_catalogue(db, catalogue.current().specs(), actor="test")
        await db.commit()
    try:
        yield ctx
    finally:
        catalogue.install(None)
        await engine.dispose()


async def _run(ctx: DCtx, wid: str, content: str | None = None, **inputs: Any) -> OrchTask:
    from app.orchestrator.scopes import scopes_for_role
    from app.workers.orchestrator import run_once

    with forbid_model_calls() as guard:
        async with ctx.maker() as db:
            await workflows.create_version(
                db,
                workflows.parse_definition(demos.DEFINITIONS_V2[wid]),
                actor="admin",
                settings=ctx.settings,
            )
            await db.commit()
        async with ctx.maker() as db:
            started = await workflows.start_run(
                db,
                wid,
                1,
                owner_user_id=ctx.user_id,
                scopes=scopes_for_role("user"),
                settings=ctx.settings,
                idempotency_key=f"demo-{uuid.uuid4().hex[:12]}",
                inputs=demos.run_inputs_v2(wid, content or CONTENT[wid], **inputs),
            )
            await db.commit()
        task_id = started.task.id
        for _ in range(60):
            await run_once(ctx.maker, ctx.settings, worker_id="demo", freefall=None)
            async with ctx.maker() as db:
                task = await db.get(OrchTask, task_id, populate_existing=True)
                assert task is not None
                if task.status in FINAL:
                    break
        else:
            raise AssertionError(f"{wid} did not finish")
    assert guard.count == 0
    return task


async def _steps(ctx: DCtx, task_id: uuid.UUID) -> dict[str, OrchStep]:
    async with ctx.maker() as db:
        rows = await db.scalars(select(OrchStep).where(OrchStep.task_id == task_id))
        return {s.step_key or "": s for s in rows}


async def _out(ctx: DCtx, step: OrchStep) -> dict[str, Any]:
    async with ctx.maker() as db:
        row = await db.get(PluginExecution, uuid.UUID(step.output["execution_id"]))
        assert row is not None and row.output is not None
        return dict(row.output)


def _rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    rows = table.get("rows")
    assert isinstance(rows, list), table.keys()
    return rows


async def _assert_zero_ai_traced_and_ledgered(ctx: DCtx, task: OrchTask) -> None:
    assert task.status == "succeeded", task.status
    async with ctx.maker() as db:
        assert await db.scalar(select(func.count()).select_from(Usage)) == 0
        usage = await ai_usage_for(db, run_id=task.id)
        assert usage.python_only and usage.input_tokens == usage.output_tokens == 0
        execs = list(
            await db.scalars(select(PluginExecution).where(PluginExecution.run_id == task.id))
        )
        events = list(await db.scalars(select(OrchEvent).where(OrchEvent.task_id == task.id)))
        steps = list(await db.scalars(select(OrchStep).where(OrchStep.task_id == task.id)))
        fx = await ledger.for_task(db, task.id)
        arts = await db.scalar(select(func.count()).select_from(Artifact))
    assert task.budget_used.get("ai_calls", 0) == 0
    # every execution succeeded, belongs to a step of this run and carries the engine fence
    by_id = {s.id: s for s in steps}
    assert execs and all(x.status == "succeeded" for x in execs)
    assert all(x.step_id in by_id and x.fence == by_id[x.step_id].fence for x in execs)
    assert all(x.worker_id == "demo" for x in execs)
    # each executed step: claimed -> started -> finished -> succeeded, linked by step_id
    for s in steps:
        names = [e.event for e in events if e.step_id == s.id]
        if s.status == "succeeded":
            for needed in (
                "step_claimed",
                "plugin_execution_started",
                "plugin_execution_finished",
                "step_succeeded",
            ):
                assert needed in names, (s.step_key, names)
        else:
            assert s.status == "skipped" and "step_skipped" in names, (s.step_key, names)
    finished = [e for e in events if e.event == "plugin_execution_finished"]
    assert {e.execution_id for e in finished} == {x.id for x in execs}
    assert [e.event for e in events].count("succeeded") == 1
    # the artifact step's effect is committed in the ledger exactly once
    art_steps = [s for s in steps if s.step_key == "artifact"]
    assert [(r.kind, r.status, r.step_id) for r in fx] == [
        ("artifact", "committed", art_steps[0].id)
    ]
    assert arts == 1


# --- A ---------------------------------------------------------------------------------------


def expected_products() -> list[dict[str, Any]]:
    seen: set[tuple[str, str, float]] = set()
    kept = []
    for r in csv.DictReader(io.StringIO(PRODUCTS_CSV)):
        key = (" ".join(r["name"].split()).casefold(), r["category"], float(r["price"]))
        if key in seen:
            continue
        seen.add(key)
        if float(r["price"]) > 0:
            kept.append(r)
    return kept


async def test_a_products_parallel(dctx: DCtx) -> None:
    task = await _run(dctx, demos.PRODUCTS_V2)
    await _assert_zero_ai_traced_and_ledgered(dctx, task)
    s = await _steps(dctx, task.id)
    rows = _rows((await _out(dctx, s["rank"]))["table"])
    kept = expected_products()
    assert len(rows) == len(kept)
    rate = demos.RATES["USD"] / demos.RATES["EUR"]
    mins: dict[str, float] = {}
    for r in kept:
        p = float(r["price"]) * rate
        mins[r["category"]] = min(mins.get(r["category"], p), p)
    for r in rows:
        assert r["category_min"] == pytest.approx(mins[r["category"]], abs=0.01)
        assert r["premium_eur"] == pytest.approx(r["price_eur"] - r["category_min"], abs=0.01)
    premiums = [r["premium_eur"] for r in sorted(rows, key=lambda r: r["value_rank"])]
    assert premiums == sorted(premiums)

    # the four independent comparisons were claimed together, in one claim transaction
    async with dctx.maker() as db:
        claimed = list(
            await db.scalars(
                select(OrchEvent).where(
                    OrchEvent.task_id == task.id, OrchEvent.event == "step_claimed"
                )
            )
        )
    at = {e.detail["step"]: e.created_at for e in claimed}
    parallel = ["cheapest", "dearest", "stats", "price_rank"]
    together = [sum(1 for k in parallel if at[k] == t) for t in {at[k] for k in parallel}]
    assert sorted(together) == [1, 3]  # three at once (max_parallel=3), then the fourth


# --- B ---------------------------------------------------------------------------------------


def _usd(f: dict[str, Any]) -> float:
    return float(f["price"]["amount"]) * demos.RATES[f["price"]["currency"]] / demos.RATES["USD"]


async def test_b_flights_default_branch(dctx: DCtx) -> None:
    task = await _run(dctx, demos.FLIGHTS_V2)
    await _assert_zero_ai_traced_and_ledgered(dctx, task)
    s = await _steps(dctx, task.id)
    for k in ("nonstop", "budget", "issues"):
        assert s[k].status == "skipped" and s[k].skip_reason == "condition_false", k
    rows = _rows((await _out(dctx, s["score"]))["table"])
    flights = json.loads(FLIGHTS_JSON)["flights"]
    assert sorted(r["id"] for r in rows) == sorted(f["id"] for f in flights)
    best = min(rows, key=lambda r: r["score_rank"])
    assert best["score"] == max(r["score"] for r in rows)


async def test_b_flights_conditional_filters(dctx: DCtx) -> None:
    flights = json.loads(FLIGHTS_JSON)["flights"]
    task = await _run(dctx, demos.FLIGHTS_V2, prefer_nonstop=True, budget_filter=True)
    await _assert_zero_ai_traced_and_ledgered(dctx, task)
    s = await _steps(dctx, task.id)
    assert s["nonstop"].status == "succeeded" and s["budget"].status == "succeeded"
    rows = _rows((await _out(dctx, s["score"]))["table"])
    want = {f["id"] for f in flights if f["stops"] == 0 and _usd(f) <= 500}
    assert {r["id"] for r in rows} == want and want


async def test_b_flights_issues_branch_runs_when_validation_removes_rows(dctx: DCtx) -> None:
    data = json.loads(FLIGHTS_JSON)
    bad = dict(data["flights"][0], id="BAD0")
    bad["price"] = {"amount": 0.0, "currency": "USD"}
    data["flights"].append(bad)
    task = await _run(dctx, demos.FLIGHTS_V2, json.dumps(data), budget_filter=True)
    await _assert_zero_ai_traced_and_ledgered(dctx, task)
    s = await _steps(dctx, task.id)
    assert s["issues"].status == "succeeded"
    assert s["nonstop"].status == "skipped" and s["budget"].status == "succeeded"
    rows = _rows((await _out(dctx, s["score"]))["table"])
    assert {r["id"] for r in rows} == {f["id"] for f in data["flights"][:-1] if _usd(f) <= 500}


# --- C ---------------------------------------------------------------------------------------


async def test_c_trading_research(dctx: DCtx) -> None:
    task = await _run(dctx, demos.TRADING_V2)
    await _assert_zero_ai_traced_and_ledgered(dctx, task)
    s = await _steps(dctx, task.id)
    bars = list(csv.DictReader(io.StringIO(CANDLES_CSV)))
    for k in ("indicators", "structure", "signals", "daily", "stats"):
        assert s[k].status == "succeeded", k
    daily = _rows((await _out(dctx, s["daily"]))["table"])
    days = sorted({b["ts"][:10] for b in bars})
    assert [r["ts"][:10] for r in daily] == days
    first = [b for b in bars if b["ts"].startswith(days[0])]
    assert daily[0]["high"] == pytest.approx(max(float(b["high"]) for b in first))
    assert daily[0]["close"] == pytest.approx(float(first[-1]["close"]))
    research = _rows((await _out(dctx, s["research"]))["table"])
    assert len(research) == len(bars)
    # the five research steps ran as one level (claimed in at most two claim passes)
    async with dctx.maker() as db:
        claimed = list(
            await db.scalars(
                select(OrchEvent.created_at).where(
                    OrchEvent.task_id == task.id,
                    OrchEvent.event == "step_claimed",
                    OrchEvent.step_id.in_(
                        [s[k].id for k in ("indicators", "structure", "signals", "daily", "stats")]
                    ),
                )
            )
        )
    assert len(set(claimed)) <= 2


async def test_c_invalid_series_skips_the_research_branch(dctx: DCtx) -> None:
    lines = CANDLES_CSV.splitlines()
    broken = "\n".join([lines[0], lines[1], lines[1], *lines[2:]])  # a duplicate timestamp
    task = await _run(dctx, demos.TRADING_V2, broken)
    s = await _steps(dctx, task.id)
    assert (await _out(dctx, s["validate"]))["valid"] is False
    for k in ("indicators", "structure", "signals", "daily", "stats"):
        assert s[k].status == "skipped" and s[k].skip_reason == "condition_false", k
    for k in ("research_join", "research", "chart", "findings", "artifact"):
        assert s[k].status == "skipped", k
    assert task.status == "succeeded"
