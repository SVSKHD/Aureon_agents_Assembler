"""Phase 2 demonstration workflows (app/plugins/demos.py) end to end on the REAL built-in
catalogue: an admin publishes each version over HTTP, a normal user starts runs over HTTP
(CSRF + Idempotency-Key), the ordinary orchestrator worker (`run_once`) executes them, and
everything happens inside `forbid_model_calls()`.

Expected domain results are computed here, independently, from the fixture files (csv/json
stdlib only), never copied from plugin output. Traces are read back over HTTP after the app's
engine is disposed, so they come from durable rows only."""

from __future__ import annotations

import csv
import io
import itertools
import json
import re
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from app.ai.attribution import ai_usage_for, forbid_model_calls
from app.models.ai import Artifact, ArtifactVersion, Usage
from app.models.orch import OrchTask
from app.models.plugins import PluginExecution
from app.plugins import catalogue, demos
from tests import test_finance_db as fin_db

make_env = fin_db.make_env

pytestmark = pytest.mark.db

FIX = Path(__file__).parent / "fixtures" / "plugins"
PRODUCTS_CSV = (FIX / "products.csv").read_text()
FLIGHTS_JSON = (FIX / "flights.json").read_text()
CANDLES_CSV = (FIX / "candles.csv").read_text()
CONTENT = {
    demos.PRODUCTS: PRODUCTS_CSV,
    demos.FLIGHTS: FLIGHTS_JSON,
    demos.FLIGHTS_XLSX: demos.flights_xlsx_base64(FLIGHTS_JSON),
    demos.CANDLES: CANDLES_CSV,
}
FINAL = ("succeeded", "failed", "cancelled")


@pytest.fixture(autouse=True)
def _builtins() -> Any:
    catalogue.install(None)  # the real built-in catalogue (the app syncs it at startup)
    yield
    catalogue.install(None)


# --- independent expectations ---------------------------------------------------------------


def expected_products() -> list[dict[str, Any]]:
    """Rows kept (dedupe on casefolded name + category + price, price > 0), cheapest first."""
    seen: set[tuple[str, str, float]] = set()
    kept = []
    for r in csv.DictReader(io.StringIO(PRODUCTS_CSV)):
        key = (" ".join(r["name"].split()).casefold(), r["category"], float(r["price"]))
        if key in seen:
            continue
        seen.add(key)
        if float(r["price"]) > 0:
            kept.append(r)
    return sorted(kept, key=lambda r: float(r["price"]))


def _minutes(d: str) -> float:
    if m := re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?", d):
        return int(m[1] or 0) * 60 + int(m[2] or 0)
    if m := re.fullmatch(r"(\d+):(\d{2})", d):
        return int(m[1]) * 60 + int(m[2])
    m = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?", d)
    assert m, d
    return int(m[1] or 0) * 60 + int(m[2] or 0)


def expected_flight_scores() -> dict[str, float]:
    """Min-max weighted score (price 0.6, duration 0.3, stops 0.1; lower is better) of the
    flights with at most one stop, prices in USD at the demo rates."""
    rows = [
        {
            "id": f["id"],
            "price": f["price"]["amount"] * demos.RATES[f["price"]["currency"]],
            "duration": _minutes(f["duration"]),
            "stops": f["stops"],
        }
        for f in json.loads(FLIGHTS_JSON)["flights"]
        if f["stops"] <= 1
    ]
    weights = {"price": 0.6, "duration": 0.3, "stops": 0.1}
    scores = dict.fromkeys((r["id"] for r in rows), 0.0)
    for col, w in weights.items():
        lo, hi = min(r[col] for r in rows), max(r[col] for r in rows)
        for r in rows:
            scores[r["id"]] += w * ((hi - r[col]) / (hi - lo) if hi > lo else 1.0)
    return scores


def expected_daily() -> list[dict[str, Any]]:
    days: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in csv.DictReader(io.StringIO(CANDLES_CSV)):
        days[r["ts"][:10]].append(r)
    return [
        {
            "ts": f"{day}T00:00:00Z",
            "open": float(bars[0]["open"]),
            "high": max(float(b["high"]) for b in bars),
            "low": min(float(b["low"]) for b in bars),
            "close": float(bars[-1]["close"]),
            "volume": float(sum(int(b["volume"]) for b in bars)),
        }
        for day, bars in sorted(days.items())
    ]


# --- helpers --------------------------------------------------------------------------------


async def _publish(env: Any, workflow_id: str) -> int:
    url = f"/api/v1/workflows/{workflow_id}/versions"
    r = await env.send("admin", "POST", url, json=demos.DEFINITIONS[workflow_id])
    assert r.status_code in (200, 201), r.text
    return int(r.json()["version"])


async def _start(env: Any, workflow_id: str, version: int, key: str) -> Any:
    hdr = {"x-csrf-token": env.csrf["a"], "Idempotency-Key": key}
    body = {"inputs": demos.run_inputs(workflow_id, CONTENT[workflow_id])}
    return await env.clients["a"].post(
        f"/api/v1/workflows/{workflow_id}/versions/{version}/runs", json=body, headers=hdr
    )


async def _drain(env: Any, run_ids: list[uuid.UUID], max_passes: int = 60) -> None:
    from app.workers.orchestrator import run_once

    for _ in range(max_passes):
        await run_once(
            env.app.state.sessionmaker, env.app.state.settings, worker_id="w", freefall=None
        )
        async with env.maker() as db:
            st = list(await db.scalars(select(OrchTask.status).where(OrchTask.id.in_(run_ids))))
        if all(s in FINAL for s in st):
            return
    raise AssertionError("runs did not finish")


async def _run(env: Any, workflow_ids: list[str]) -> tuple[dict[str, dict[str, Any]], int]:
    """Publish (admin) and run (user a) each workflow under the model-call guard.
    Returns ({workflow_id: run start body}, attempted model calls)."""
    started: dict[str, dict[str, Any]] = {}
    with forbid_model_calls() as guard:
        for wid in workflow_ids:
            version = await _publish(env, wid)
            r = await _start(env, wid, version, f"demo-{wid}-0001")
            assert r.status_code == 201, r.text
            started[wid] = r.json()
        await _drain(env, [uuid.UUID(s["run_id"]) for s in started.values()])
    return started, guard.count


async def _execs(env: Any, run_id: str) -> list[PluginExecution]:
    async with env.maker() as db:
        return list(
            await db.scalars(
                select(PluginExecution)
                .where(PluginExecution.run_id == uuid.UUID(run_id))
                .order_by(PluginExecution.started_at)
            )
        )


def _output(execs: list[PluginExecution], plugin_id: str) -> dict[str, Any]:
    found = [x for x in execs if x.plugin_id == plugin_id]
    assert found and found[-1].output is not None, plugin_id
    out: dict[str, Any] = found[-1].output
    return out


async def _assert_zero_ai_and_traced(env: Any, wid: str, start: dict[str, Any]) -> dict[str, Any]:
    """Run succeeded, no ai.usage rows, and the durable trace is complete. Returns the trace."""
    run_id, corr = uuid.UUID(start["run_id"]), start["correlation_id"]
    defn = demos.DEFINITIONS[wid]
    async with env.maker() as db:
        task = await db.get(OrchTask, run_id)
        usage_rows = await db.scalar(select(func.count()).select_from(Usage))
        by_run = await ai_usage_for(db, run_id=run_id)
        by_corr = await ai_usage_for(db, correlation_id=uuid.UUID(corr))
    assert task is not None and task.status == "succeeded", wid
    assert usage_rows == 0 and by_run.python_only and by_corr.python_only
    assert by_run.input_tokens == by_run.output_tokens == 0

    # Read back with a fresh connection pool: durable rows only.
    await env.app.state.engine.dispose()
    trace = (await env.get("a", f"/api/v1/observatory/traces/{corr}")).json()
    detail = (await env.get("a", f"/api/v1/observatory/runs/{run_id}")).json()
    assert trace["parent_links_complete"] is True
    assert trace["ai_calls"] == [] and trace["ai_totals"]["calls"] == 0
    steps = detail["steps"]
    assert [s["name"] for s in steps] == [s["key"] for s in defn["steps"]]
    assert [f"{s['plugin_id']}@{s['plugin_version']}" for s in steps] == [
        s["plugin"] for s in defn["steps"]
    ]
    execs = {x["id"]: x for x in trace["executions"]}
    assert len(execs) == len(steps)
    for x in execs.values():
        assert x["status"] == "succeeded" and x["python_only"] is True and x["ai_calls"] == 0
        assert x["run_id"] == str(run_id) and x["workflow_id"] == wid
        assert x["correlation_id"] == corr
    by_step = {x["step_id"]: x for x in execs.values()}
    events = trace["events"]
    uuids = {e["event_uuid"] for e in events}
    assert [e["event"] for e in events if e["parent_event_uuid"] is None] == ["created"]
    assert all(e["parent_event_uuid"] in uuids for e in events if e["parent_event_uuid"])
    for s in steps:
        x = by_step[s["id"]]  # every step's execution links run, step and plugin version
        assert (x["plugin_id"], x["plugin_version"]) == (s["plugin_id"], s["plugin_version"])
        seq = [e for e in events if e["step_id"] == s["id"]]
        assert [e["event"] for e in seq] == [
            "step_started", "plugin_execution_started", "plugin_execution_finished",
            "step_succeeded",
        ], wid  # fmt: skip
        for prev, nxt in itertools.pairwise(seq):
            assert nxt["parent_event_uuid"] == prev["event_uuid"]
        fin = seq[2]
        assert fin["execution_id"] == x["id"] and fin["status"] == "succeeded"
        assert fin["detail"]["ai_calls"] == 0
    out: dict[str, Any] = trace
    return out


# --- per-workflow demonstrations ------------------------------------------------------------


async def test_a_products_compare(make_env: Any) -> None:
    async with make_env() as env:
        started, attempts = await _run(env, [demos.PRODUCTS])
        assert attempts == 0
        start = started[demos.PRODUCTS]
        await _assert_zero_ai_and_traced(env, demos.PRODUCTS, start)
        execs = await _execs(env, start["run_id"])

    result = _output(execs, "report.json.result")["result"]
    rows = result["tables"]["table"]["rows"]
    want = expected_products()
    assert len(rows) == len(want) == 5
    by_rank = sorted(rows, key=lambda r: (r["price_rank"], r["sku"]))
    assert [r["sku"] for r in by_rank] == [r["sku"] for r in want]
    cheapest = by_rank[0]
    assert cheapest["sku"] == want[0]["sku"] == "B200" and cheapest["price_rank"] == 1
    assert cheapest["price_eur"] == round(float(want[0]["price"]) / demos.RATES["EUR"], 2)
    for r in rows:  # premium over the cheapest product of the same category, in EUR
        cat_min = min(x["price_eur"] for x in rows if x["category"] == r["category"])
        assert r["premium_eur"] == pytest.approx(r["price_eur"] - cat_min, abs=0.011)
    assert not any(r["name"].startswith("=") for r in rows)  # the invalid -3 row is gone


async def test_b_flights_compare_json_and_excel_with_artifact(make_env: Any) -> None:
    async with make_env() as env:
        wids = [demos.FLIGHTS, demos.FLIGHTS_XLSX]
        started, attempts = await _run(env, wids)
        assert attempts == 0
        scores = expected_flight_scores()
        best = max(scores, key=lambda k: scores[k])
        user_a = env.ids["a"]
        for wid in wids:
            start = started[wid]
            await _assert_zero_ai_and_traced(env, wid, start)
            execs = await _execs(env, start["run_id"])
            table = _output(execs, "analysis.score.weighted")["table"]
            got = {r["id"]: r for r in table["rows"]}
            assert set(got) == set(scores), wid  # the 2-stop flight was filtered out
            for fid, s in scores.items():
                assert got[fid]["score"] == pytest.approx(s, abs=1e-5), (wid, fid)
            top = next(r for r in table["rows"] if r["score_rank"] == 1)
            assert top["id"] == best == "DL2", wid

            draft = next(x for x in execs if x.plugin_id == "report.artifact.draft")
            assert draft.artifact_refs and len(draft.artifact_refs) == 1
            art_id = uuid.UUID(draft.artifact_refs[0].removeprefix("artifact:"))
            async with env.maker() as db:
                task = await db.get(OrchTask, uuid.UUID(start["run_id"]))
                art = await db.get(Artifact, art_id)
                ver = await db.scalar(
                    select(ArtifactVersion).where(ArtifactVersion.artifact_id == art_id)
                )
            assert task is not None and art is not None and ver is not None
            assert art.user_id == task.owner_user_id == user_a and art.kind == "table"
            saved = json.loads(ver.content)
            assert {r["id"] for r in saved["rows"]} == set(scores)


async def test_c_candles_daily(make_env: Any) -> None:
    async with make_env() as env:
        started, attempts = await _run(env, [demos.CANDLES])
        assert attempts == 0
        start = started[demos.CANDLES]
        await _assert_zero_ai_and_traced(env, demos.CANDLES, start)
        execs = await _execs(env, start["run_id"])

    validation = _output(execs, "research.ohlc.validate")
    assert validation["valid"] is True and validation["candle_count"] == 72
    want = expected_daily()
    result = _output(execs, "report.json.result")["result"]
    daily = result["tables"]["table"]["rows"]
    assert len(daily) == len(want) == 3
    for got, exp in zip(daily, want, strict=True):
        assert got["ts"] == exp["ts"]
        for k in ("open", "high", "low", "close", "volume"):
            assert got[k] == pytest.approx(exp[k]), (exp["ts"], k)
    chart = result["data"]
    assert chart["kind"] == "candlestick" and chart["point_count"] == 3
    assert [c["close"] for c in chart["candles"]] == pytest.approx([d["close"] for d in want])
    stats = {c["name"]: c for c in _output(execs, "analysis.stats.summary")["columns"]}
    assert stats["high"]["max"] == pytest.approx(max(d["high"] for d in want))
    assert stats["volume"]["sum"] == pytest.approx(sum(d["volume"] for d in want))


# --- cross-workflow reuse -------------------------------------------------------------------


async def test_all_demos_share_plugins_with_zero_ai(make_env: Any) -> None:
    wids = list(demos.DEFINITIONS)
    shared = demos.shared_plugins(wids)
    n_shared = len(shared)
    assert n_shared >= 5  # common capabilities, not one-off plugins
    async with make_env() as env:
        started, attempts = await _run(env, wids)
        assert attempts == 0
        for wid in wids:
            await _assert_zero_ai_and_traced(env, wid, started[wid])
        stats = (await env.get("a", "/api/v1/observatory/analytics")).json()
        usage = (await env.get("a", "/api/v1/plugins/usage")).json()
        async with env.maker() as db:
            usage_rows = await db.scalar(select(func.count()).select_from(Usage))

    total_steps = sum(len(demos.DEFINITIONS[w]["steps"]) for w in wids)
    t = stats["totals"]
    assert t["executions"] == t["ran"] == t["python_only"] == total_steps
    assert t["ai_assisted"] == 0 and t["failed"] == 0
    assert stats["ai_calls"] == 0 and stats["ai_by_purpose"] == [] and usage_rows == 0
    assert stats["ai_dependency_ratio"] == 0 and stats["python_only_ratio"] == 1
    assert stats["estimated_avoided_ai_calls"]["label"] == "estimate"

    multi = {
        f"{u['plugin_id']}@{u['plugin_version']}": u["distinct_workflows"]
        for u in usage
        if u["distinct_workflows"] >= 2
    }
    assert len(multi) >= n_shared
    for ref, wfs in shared.items():
        assert multi[ref] == len(wfs), ref
    assert sum(u["python_only"] for u in usage) == total_steps


async def test_products_rerun_is_idempotent_and_reuses_plugin_versions(make_env: Any) -> None:
    wid = demos.PRODUCTS
    async with make_env() as env:
        with forbid_model_calls() as guard:
            version = await _publish(env, wid)
            first = await _start(env, wid, version, "demo-products-key-1")
            assert first.status_code == 201
            run1 = first.json()["run_id"]
            await _drain(env, [uuid.UUID(run1)])
            before = {
                u["plugin_id"]: u for u in (await env.get("a", "/api/v1/plugins/usage")).json()
            }
            n1 = len(await _execs(env, run1))

            again = await _start(env, wid, version, "demo-products-key-1")
            assert again.status_code == 200 and again.json()["run_id"] == run1
            assert again.json()["created"] is False
            await _drain(env, [uuid.UUID(run1)])
            async with env.maker() as db:
                total = await db.scalar(select(func.count()).select_from(PluginExecution))
            assert n1 == total == len(demos.DEFINITIONS[wid]["steps"])  # nothing re-executed

            second = await _start(env, wid, version, "demo-products-key-2")
            assert second.status_code == 201
            run2 = second.json()["run_id"]
            assert run2 != run1
            await _drain(env, [uuid.UUID(run2)])
        assert guard.count == 0
        after = {u["plugin_id"]: u for u in (await env.get("a", "/api/v1/plugins/usage")).json()}
        e1, e2 = await _execs(env, run1), await _execs(env, run2)

    pinned = demos.plugin_refs(wid)
    assert {f"{x.plugin_id}@{x.plugin_version}" for x in e1} == pinned
    assert {f"{x.plugin_id}@{x.plugin_version}" for x in e2} == pinned
    for ref in pinned:
        pid = ref.split("@")[0]
        assert before[pid]["distinct_runs"] == 1 and after[pid]["distinct_runs"] == 2, pid
        assert after[pid]["executions"] == before[pid]["executions"] + 1
        assert after[pid]["plugin_version"] == before[pid]["plugin_version"]
    assert (
        _output(e1, "report.json.result")["sha256"] == _output(e2, "report.json.result")["sha256"]
    )  # deterministic: same inputs, same pinned versions, same result
