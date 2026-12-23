"""/api/v1/runtime over HTTP against PostgreSQL 17 (PHASE_3_CONTRACTS.md section 8).

Real graph runs: published through POST /api/v1/workflows (v2), started through the HTTP run
endpoint and executed by the orchestrator worker's real `run_once`. Every value the API returns
is compared with the durable rows it must come from; an unmeasured value must be null.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.models.plugins import PluginExecution
from app.models.runtime import OrchControlRequest
from app.plugins import catalogue, registry
from tests import graph_kit as gk
from tests import test_finance_db as fin_db
from tests import test_runtime_api_unit as shapes

make_env = fin_db.make_env

pytestmark = pytest.mark.db

R = "/api/v1/runtime"
TERMINAL = ("succeeded", "failed", "cancelled")

DIAMOND = gk.definition(
    "rt.diamond",
    [
        gk.step("items", "test.graph.items", inputs={"n": 3}),
        gk.step("left", "test.graph.add", depends_on=["items"], inputs={"x": 1, "y": 2}),
        gk.step(
            "right",
            "test.graph.sleep_echo",
            depends_on=["items"],
            inputs={"seconds": 0.05, "value": 7},
        ),
        gk.step(
            "never",
            "test.graph.add",
            depends_on=["items"],
            inputs={"x": 5},
            when={"op": "eq", "args": [1, 2]},
        ),
        gk.step(
            "total",
            "test.graph.total",
            depends_on=["left", "right"],
            input_refs={"values": "step:items.items"},
        ),
    ],
    max_parallel=3,
)

V1 = {
    "id": "rt.legacy",
    "title": "Legacy flow",
    "steps": [
        {"key": "upper", "plugin": "test.text.upper@1.0.0", "inputs": {"text": "a b"}},
        {
            "key": "count",
            "plugin": "test.text.count@1.0.0",
            "input_refs": {"text": "step:upper.text"},
        },
    ],
}


@pytest.fixture
async def registered(db_clean: str) -> AsyncIterator[None]:
    catalogue.install(catalogue.Catalogue(gk.ALL_SPECS))
    gk.FLAKY.clear()
    try:
        yield None
    finally:
        catalogue.install(None)


async def _sync(env: Any) -> None:
    async with env.maker() as db:
        await registry.sync_catalogue(db, gk.ALL_SPECS, actor="test")
        await db.commit()


def _settings(env: Any) -> Settings:
    return gk.tuned(env.app.state.settings)


async def _publish(env: Any, defn: dict[str, Any]) -> dict[str, Any]:
    r = await env.send("admin", "POST", f"/api/v1/workflows/{defn['id']}/versions", json=defn)
    assert r.status_code in (200, 201), r.text
    return dict(r.json())


async def _start(env: Any, wid: str, who: str = "a", inputs: dict[str, Any] | None = None) -> str:
    hdr = {"x-csrf-token": env.csrf[who], "Idempotency-Key": f"run-{uuid.uuid4().hex[:12]}"}
    r = await env.clients[who].post(
        f"/api/v1/workflows/{wid}/versions/1/runs", json={"inputs": inputs or {}}, headers=hdr
    )
    assert r.status_code == 201, r.text
    return str(r.json()["run_id"])


async def _drain(
    env: Any, run_id: str, *, until: tuple[str, ...] = TERMINAL, passes: int = 80
) -> OrchTask:
    import asyncio

    from app.workers.orchestrator import run_once

    for _ in range(passes):
        ran = await run_once(env.maker, _settings(env), worker_id="rt-w1", freefall=None)
        async with env.maker() as db:
            task = await db.get(OrchTask, uuid.UUID(run_id), populate_existing=True)
            assert task is not None
            if task.status in until:
                return task
        if not ran:
            await asyncio.sleep(0.2)
    raise AssertionError("run did not reach " + "/".join(until))


async def _ctl(
    env: Any, who: str, run_id: str, action: str, body: Any = None, key: str | None = None
) -> Any:
    hdr = {"x-csrf-token": env.csrf[who], "Idempotency-Key": key or f"k-{uuid.uuid4().hex}"}
    return await env.clients[who].post(f"{R}/runs/{run_id}/{action}", json=body, headers=hdr)


def _iso(v: Any) -> str | None:
    return v.isoformat().replace("+00:00", "Z") if v is not None else None


def _same_time(api: str | None, db: Any) -> bool:
    if api is None or db is None:
        return api is None and db is None
    from datetime import datetime

    return datetime.fromisoformat(api.replace("Z", "+00:00")) == db


# --- shapes, values from durable rows, null-not-zero ----------------------------------------------


async def test_graph_run_detail_matches_durable_rows(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        version = await _publish(env, DIAMOND)
        assert version["schema_version"] == 2 and version["plan_sha256"]
        assert version["definition"]["schema_version"] == 2
        rid = await _start(env, DIAMOND["id"])

        # before any worker pass: every step pending, nothing measured
        before = (await env.get("a", f"{R}/runs/{rid}")).json()
        assert before["status"] == "queued" and before["engine"] == "graph"
        for st in before["steps"]:
            assert st["status"] == "pending"
            for name in ("queue_ms", "duration_ms", "cpu_ms", "peak_memory_bytes"):
                assert st[name] is None, (st["key"], name)
            assert st["execution_id"] is None and st["isolation"] is None

        done = await _drain(env, rid)
        assert done.status == "succeeded"
        r = await env.get("a", f"{R}/runs/{rid}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        d = r.json()
        # operator identity (worker, sandbox, lease fence) is an admin-only projection (SR-10)
        da = {st["key"]: st for st in (await env.get("admin", f"{R}/runs/{rid}")).json()["steps"]}

        # shape = section 8 (+ the documented optional additions)
        assert set(d) == shapes.SUMMARY | shapes.DETAIL_EXTRA | shapes.DETAIL_ADDITIONS
        for st in d["steps"]:
            assert set(st) == shapes.STEP | shapes.STEP_ADDITIONS

        async with env.maker() as db:
            task = await db.get(OrchTask, uuid.UUID(rid))
            steps = {
                s.step_key: s
                for s in await db.scalars(select(OrchStep).where(OrchStep.task_id == task.id))
            }
            execs = {
                x.id: x
                for x in await db.scalars(
                    select(PluginExecution).where(PluginExecution.run_id == task.id)
                )
            }
        assert task is not None
        assert d["id"] == rid and d["workflow_id"] == "rt.diamond" and d["workflow_version"] == 1
        assert d["python_only"] is True and d["paused"] is False and d["cancel_requested"] is False
        assert d["ai_calls"] == 0 and d["ai_tokens"] == 0  # no ai.usage row: a measured zero
        assert d["correlation_id"] == str(task.correlation_id)
        assert d["budget"] == task.budget and d["budget_used"] == task.budget_used
        assert d["step_counts"] == {"succeeded": 4, "skipped": 1}
        assert _same_time(d["finished_at"], task.finished_at)
        assert sorted((e["from"], e["to"]) for e in d["edges"]) == sorted(
            [
                ("items", "left"),
                ("items", "right"),
                ("items", "never"),
                ("left", "total"),
                ("right", "total"),
            ]
        )

        by_key = {st["key"]: st for st in d["steps"]}
        never = by_key["never"]
        assert never["status"] == "skipped" and never["skip_reason"] == "condition_false"
        assert never["condition"] == {"op": "eq", "args": [1, 2]}
        for name in ("execution_id", "isolation", "duration_ms", "cpu_ms", "peak_memory_bytes",
                     "resource_source", "queue_ms", "python_only", "artifact_refs"):  # fmt: skip
            assert never[name] is None, name

        for key in ("items", "left", "right", "total"):
            st, row = by_key[key], steps[key]
            x = execs[uuid.UUID(st["execution_id"])]
            assert x.step_id == row.id and st["id"] == str(row.id)
            assert st["status"] == row.status == "succeeded"
            assert (st["plugin_id"], st["plugin_version"]) == (row.plugin_id, row.plugin_version)
            assert st["depends_on"] == list(row.depends_on)
            assert st["trigger_rule"] == "all_success"
            assert st["attempt"] == row.attempt and st["max_attempts"] == row.max_attempts
            assert st["checkpoint_seq"] == row.checkpoint_seq and st["fence"] is None
            assert da[key]["fence"] == row.fence and da[key]["worker_id"] == x.worker_id
            assert _same_time(st["ready_at"], row.ready_at)
            assert _same_time(st["started_at"], row.started_at)
            assert _same_time(st["finished_at"], row.finished_at)
            expected_q = (
                max(0, int((row.started_at - row.ready_at).total_seconds() * 1000))
                if row.ready_at and row.started_at
                else None
            )
            assert st["queue_ms"] == expected_q
            # resources: exactly the execution row's values
            assert st["isolation"] == x.isolation == "inproc"
            assert st["duration_ms"] == x.duration_ms is not None
            assert st["cpu_ms"] == x.cpu_ms
            assert st["peak_memory_bytes"] is None and x.peak_memory_bytes is None  # never 0
            assert st["resource_source"] == x.resource_source
            assert st["worker_id"] is None and st["sandbox_id"] is None  # owner view
            assert x.worker_id == "rt-w1"
            assert st["python_only"] is True and st["execution_status"] == "succeeded"
            assert st["artifact_refs"] == list(x.artifact_refs)
        # the parallel level really is one level in the compiled plan
        g = (await env.get("a", f"{R}/workflows/rt.diamond/versions/1/graph")).json()
        assert g == {**g, "plan_sha256": version["plan_sha256"], "schema_version": 2}
        assert g["levels"] == [["items"], ["left", "never", "right"], ["total"]]
        assert {n["key"] for n in g["nodes"]} == set(by_key)
        assert sorted((e["from"], e["to"]) for e in g["edges"]) == sorted(
            (e["from"], e["to"]) for e in d["edges"]
        )


async def test_list_filters_paging_and_owner_scope(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, DIAMOND)
        a1 = await _start(env, "rt.diamond", "a")
        a2 = await _start(env, "rt.diamond", "a")
        b1 = await _start(env, "rt.diamond", "b")
        queued = (await env.get("a", f"{R}/runs?status=queued")).json()
        assert {i["id"] for i in queued["items"]} == {a1, a2}
        await _drain(env, a1)

        page = (await env.get("a", f"{R}/runs?limit=1")).json()
        assert set(page) == {"items", "total", "limit", "offset"}
        assert page["total"] == 2 and page["limit"] == 1 and len(page["items"]) == 1
        assert set(page["items"][0]) == shapes.SUMMARY
        second = (await env.get("a", f"{R}/runs?limit=1&offset=1")).json()
        assert {page["items"][0]["id"], second["items"][0]["id"]} == {a1, a2}

        ok = (await env.get("a", f"{R}/runs?status=succeeded&workflow_id=rt.diamond")).json()
        assert a1 in [i["id"] for i in ok["items"]]
        assert all(i["status"] == "succeeded" for i in ok["items"])
        assert (await env.get("a", f"{R}/runs?status=bogus")).status_code == 422
        assert (await env.get("a", f"{R}/runs?limit=101")).status_code == 422
        assert (await env.get("a", f"{R}/runs?workflow_id=nope")).json()["total"] == 0

        admin = (await env.get("admin", f"{R}/runs?limit=100")).json()
        assert {i["id"] for i in admin["items"]} == {a1, a2, b1}  # an admin sees all
        b = (await env.get("b", f"{R}/runs")).json()
        assert [i["id"] for i in b["items"]] == [b1]

        # another user's run: 404 everywhere, never 403 (existence is not revealed)
        for path in (f"{R}/runs/{a1}", f"{R}/runs/{a1}/events"):
            assert (await env.get("b", path)).status_code == 404, path
        for action in ("pause", "resume", "cancel", "retry"):
            assert (await _ctl(env, "b", a2, action)).status_code == 404, action
        rec = await _ctl(env, "b", a2, f"steps/{uuid.uuid4()}/reconcile", {"decision": "done"})
        assert rec.status_code == 404
        assert (await env.get("a", f"{R}/runs/{uuid.uuid4()}")).status_code == 404
        assert (await env.get("admin", f"{R}/runs/{a1}")).status_code == 200

        from httpx import ASGITransport, AsyncClient

        anon = AsyncClient(transport=ASGITransport(app=env.app), base_url="https://test")
        try:
            assert (await anon.get(f"{R}/runs")).status_code == 401
            assert (await anon.get(f"{R}/runs/{a1}")).status_code == 401
        finally:
            await anon.aclose()


async def test_event_cursor_paging(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, DIAMOND)
        rid = await _start(env, "rt.diamond")
        await _drain(env, rid)
        async with env.maker() as db:
            all_ids = list(
                await db.scalars(
                    select(OrchEvent.id)
                    .where(OrchEvent.task_id == uuid.UUID(rid))
                    .order_by(OrchEvent.id)
                )
            )
        assert len(all_ids) > 10
        seen: list[int] = []
        cursor: int | None = None
        while True:
            q = "?limit=4" + (f"&after_id={cursor}" if cursor is not None else "")
            page = (await env.get("a", f"{R}/runs/{rid}/events{q}")).json()
            assert set(page) == {"items", "last_id"}
            ids = [e["id"] for e in page["items"]]
            assert ids == sorted(ids) and len(ids) <= 4
            seen += ids
            if not ids:
                assert page["last_id"] == cursor  # the cursor stays put
                break
            assert page["last_id"] == ids[-1]
            cursor = page["last_id"]
        assert seen == all_ids
        first = (await env.get("a", f"{R}/runs/{rid}/events?limit=500")).json()
        assert [e["id"] for e in first["items"]] == all_ids
        ev = first["items"][0]
        assert ev["task_id"] == rid and "event_uuid" in ev and "detail" in ev
        # the trace reflects execution accounting
        fin = [e for e in first["items"] if e["event"] == "plugin_execution_finished"]
        assert len(fin) == 4
        assert all(e["detail"]["isolation"] == "inproc" for e in fin)
        assert all(e["detail"]["worker_id"] == "rt-w1" for e in fin)
        assert all("peak_memory_bytes" not in e["detail"] for e in fin)  # unmeasured: absent
        assert (await env.get("a", f"{R}/runs/{rid}/events?limit=501")).status_code == 422
        empty = (await env.get("a", f"{R}/runs/{rid}/events?after_id={all_ids[-1]}")).json()
        assert empty == {"items": [], "last_id": all_ids[-1]}


# --- controls -----------------------------------------------------------------------------------


async def test_graph_controls_idempotency_csrf_and_conflicts(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, DIAMOND)
        rid = await _start(env, "rt.diamond")

        url = f"{R}/runs/{rid}/pause"
        no_csrf = await env.clients["a"].post(url, headers={"Idempotency-Key": "k" * 12})
        assert no_csrf.status_code == 403
        no_key = await env.send("a", "POST", url)
        assert no_key.status_code == 422

        p1 = await _ctl(env, "a", rid, "pause", {"reason": "look"}, key="pause-key-1")
        assert p1.status_code == 200, p1.text
        assert p1.json()["paused"] is True and set(p1.json()) >= shapes.DETAIL_EXTRA
        again = await _ctl(env, "a", rid, "pause", {"reason": "look"}, key="pause-key-1")
        assert again.status_code == 200 and again.headers.get("idempotent-replayed") == "true"
        other = await _ctl(env, "a", rid, "resume", key="pause-key-1")
        assert other.status_code == 409
        assert other.json()["detail"]["code"] == "idempotency_conflict"
        assert len(await _events(env, rid, "run_paused")) == 1  # acted once

        # paused: a worker pass claims nothing
        await _drain(env, rid, until=("queued",), passes=1)
        async with env.maker() as db:
            n = await db.scalar(
                select(func.count())
                .select_from(OrchStep)
                .where(OrchStep.task_id == uuid.UUID(rid), OrchStep.status != "pending")
            )
        assert n == 0

        r = await _ctl(env, "a", rid, "resume")
        assert r.status_code == 200 and r.json()["paused"] is False
        assert await _events(env, rid, "run_resumed")

        nr = await _ctl(env, "a", rid, "retry")
        assert nr.status_code == 409 and nr.json()["detail"]["code"] == "not_retryable"

        c = await _ctl(env, "a", rid, "cancel", {"reason": "operator says stop"})
        assert c.status_code == 200 and c.json()["status"] == "cancelled"
        assert c.json()["step_counts"] == {"cancelled": 5}
        for action in ("cancel", "pause", "resume"):
            late = await _ctl(env, "a", rid, action)
            assert late.status_code == 409, action
            assert late.json()["detail"]["code"] == "task_finished"
        # the free-text reason is audited, never written to the trace
        async with env.maker() as db:
            details = [e.detail for e in await _events(env, rid)]
        assert "operator says stop" not in str(details)
        audit_rows = await env.sql(
            "SELECT details FROM audit.audit_events WHERE event_type = 'runtime_run_cancel'"
        )
        assert audit_rows and audit_rows[0][0]["reason"] == "operator says stop"

        # retry of a cancelled graph run re-queues it; the worker finishes it
        unknown = await _ctl(env, "a", rid, "retry", {"step_keys": ["nope"]})
        assert unknown.status_code == 422
        assert unknown.json()["detail"]["code"] == "unknown_step_key"
        rt = await _ctl(env, "a", rid, "retry", {})
        assert rt.status_code == 200 and rt.json()["status"] == "queued"
        done = await _drain(env, rid)
        assert done.status == "succeeded"
        # a failed retry/control forgets its key; successful ones were recorded once each
        async with env.maker() as db:
            actions = sorted(
                await db.scalars(
                    select(OrchControlRequest.action).where(
                        OrchControlRequest.task_id == uuid.UUID(rid)
                    )
                )
            )
        assert actions == ["cancel", "pause", "resume", "retry"]
        assert (await _ctl(env, "a", rid, "retry")).status_code == 409


async def test_retry_sets_the_pause_state_explicitly(make_env: Any, registered: None) -> None:
    """F-1 through the API: a run paused then cancelled is retried unpaused by default;
    `paused: true` keeps it paused until Resume; the field is part of the idempotency digest."""
    async with make_env() as env:
        await _sync(env)
        await _publish(env, DIAMOND)
        rid = await _start(env, "rt.diamond")
        assert (await _ctl(env, "a", rid, "pause")).json()["paused"] is True
        c = await _ctl(env, "a", rid, "cancel")
        assert c.json()["status"] == "cancelled" and c.json()["paused"] is True

        held = await _ctl(env, "a", rid, "retry", {"paused": True}, key="retry-f1-key-1")
        assert held.status_code == 200, held.text
        assert held.json()["status"] == "queued" and held.json()["paused"] is True
        await _drain(env, rid, until=("queued",), passes=2)
        async with env.maker() as db:
            moved = await db.scalar(
                select(func.count())
                .select_from(OrchStep)
                .where(OrchStep.task_id == uuid.UUID(rid), OrchStep.status != "pending")
            )
        assert moved == 0  # stays paused
        clash = await _ctl(env, "a", rid, "retry", {"paused": False}, key="retry-f1-key-1")
        assert clash.status_code == 409
        assert clash.json()["detail"]["code"] == "idempotency_conflict"
        assert (await _ctl(env, "a", rid, "resume")).json()["paused"] is False
        assert (await _drain(env, rid)).status == "succeeded"

        rid2 = await _start(env, "rt.diamond")
        await _ctl(env, "a", rid2, "pause")
        await _ctl(env, "a", rid2, "cancel")
        run = await _ctl(env, "a", rid2, "retry")
        assert run.json()["status"] == "queued" and run.json()["paused"] is False
        assert (await _drain(env, rid2)).status == "succeeded"  # no Resume needed
        ev = (await _events(env, rid2, "run_retry_requested"))[0].detail
        assert ev["paused"] is False and ev["was_paused"] is True
        bad = await _ctl(env, "a", rid2, "retry", {"paused": "maybe"})
        assert bad.status_code == 422


async def _events(env: Any, rid: str, name: str | None = None) -> list[OrchEvent]:
    async with env.maker() as db:
        stmt = select(OrchEvent).where(OrchEvent.task_id == uuid.UUID(rid)).order_by(OrchEvent.id)
        if name:
            stmt = stmt.where(OrchEvent.event == name)
        return list(await db.scalars(stmt))


async def test_reconcile_admin_only_and_uncertain_only(
    make_env: Any, registered: None, tmp_path: Path
) -> None:
    f = tmp_path / "effects.txt"
    defn = gk.definition(
        "rt.fx",
        [
            gk.step("fx", "test.graph.effect_crash", inputs={"effect_file": str(f)}),
            gk.step("after", "test.graph.add", depends_on=["fx"], inputs={"x": 1}),
        ],
    )
    async with make_env() as env:
        await _sync(env)
        await _publish(env, defn)
        rid = await _start(env, "rt.fx")
        for _ in range(4):
            await _drain(env, rid, until=("queued", *TERMINAL), passes=1)
        d = (await env.get("a", f"{R}/runs/{rid}")).json()
        fx = next(s for s in d["steps"] if s["key"] == "fx")
        after = next(s for s in d["steps"] if s["key"] == "after")
        assert fx["status"] == "uncertain" and after["status"] == "pending"
        assert [e["status"] for e in d["side_effects"]] == ["uncertain"]
        assert d["side_effects"][0]["step_id"] == fx["id"]

        path = f"steps/{fx['id']}/reconcile"
        bad = await _ctl(env, "admin", rid, path, {"decision": "maybe"})
        assert bad.status_code == 422
        forbidden = await _ctl(env, "a", rid, path, {"decision": "done"})  # the owner, no admin
        assert forbidden.status_code == 403
        not_step = await _ctl(env, "admin", rid, f"steps/{after['id']}/reconcile",
                              {"decision": "done"})  # fmt: skip
        assert not_step.status_code == 409 and not_step.json()["detail"]["code"] == "not_uncertain"
        missing = await _ctl(env, "admin", rid, f"steps/{uuid.uuid4()}/reconcile",
                             {"decision": "done"})  # fmt: skip
        assert missing.status_code == 404

        ok = await _ctl(
            env, "admin", rid, path, {"decision": "done", "note": "checked"}, "reconcile-1"
        )
        assert ok.status_code == 200, ok.text
        fx2 = next(s for s in ok.json()["steps"] if s["key"] == "fx")
        assert fx2["status"] == "succeeded"
        assert [e["status"] for e in ok.json()["side_effects"]] == ["reconciled_done"]
        replay = await _ctl(env, "admin", rid, path, {"decision": "done", "note": "checked"},
                            "reconcile-1")  # fmt: skip
        assert replay.status_code == 200 and len(await _events(env, rid, "step_reconciled")) == 1
        done = await _drain(env, rid)
        assert done.status == "succeeded"
        assert f.read_text().splitlines() == ["x"]  # the effect happened once


async def test_legacy_sequential_run_controls_and_shape(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, V1)
        rid = await _start(env, "rt.legacy")
        d = (await env.get("a", f"{R}/runs/{rid}")).json()
        assert d["engine"] == "sequential" and d["python_only"] is None
        assert d["budget"] is None and d["budget_used"] is None
        assert [s["key"] for s in d["steps"]] == ["1", "2"]
        assert [s["depends_on"] for s in d["steps"]] == [[], ["1"]]
        assert [(e["from"], e["to"]) for e in d["edges"]] == [("1", "2")]
        assert all(s["trigger_rule"] is None and s["checkpoint_seq"] is None for s in d["steps"])

        assert (await _ctl(env, "a", rid, "pause")).json()["paused"] is True
        assert (await _ctl(env, "a", rid, "resume")).json()["paused"] is False
        retry = await _ctl(env, "a", rid, "retry")
        assert retry.status_code == 409 and retry.json()["detail"]["code"] == "sequential_run"
        step_id = d["steps"][0]["id"]
        rec = await _ctl(env, "admin", rid, f"steps/{step_id}/reconcile", {"decision": "done"})
        assert rec.status_code == 409 and rec.json()["detail"]["code"] == "sequential_run"

        done = await _drain(env, rid)
        assert done.status == "succeeded"
        d = (await env.get("a", f"{R}/runs/{rid}")).json()
        assert d["step_counts"] == {"succeeded": 2}
        for st in d["steps"]:
            assert st["execution_id"] and st["isolation"] == "inproc"
            assert st["queue_ms"] is None  # sequential steps record no ready_at
        c = await _ctl(env, "a", rid, "cancel")
        assert c.status_code == 409 and c.json()["detail"]["code"] == "task_finished"

        g = (await env.get("a", f"{R}/workflows/rt.legacy/versions/1/graph")).json()
        assert g["schema_version"] == 1 and g["plan_sha256"] is None
        assert g["levels"] == [["upper"], ["count"]]
        assert [(e["from"], e["to"]) for e in g["edges"]] == [("upper", "count")]
        missing = await env.get("a", f"{R}/workflows/rt.legacy/versions/9/graph")
        assert missing.status_code == 404


async def test_v2_publish_rejects_invalid_graphs(make_env: Any, registered: None) -> None:
    cyc = gk.definition(
        "rt.cycle",
        [
            gk.step("a", "test.graph.add", depends_on=["b"], inputs={"x": 1}),
            gk.step("b", "test.graph.add", depends_on=["a"], inputs={"x": 1}),
        ],
    )
    async with make_env() as env:
        await _sync(env)
        url = "/api/v1/workflows/rt.cycle/versions"
        r = await env.send("admin", "POST", url, json=cyc)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "cycle"
        assert (await env.send("a", "POST", url, json=cyc)).status_code == 403
        junk = await env.send("admin", "POST", url, json={**cyc, "schema_version": 3})
        assert junk.status_code == 422
        assert (await env.get("a", f"{R}/workflows/rt.cycle/versions/1/graph")).status_code == 404
        ok = await _publish(env, DIAMOND)
        got = (await env.get("a", "/api/v1/workflows/rt.diamond/versions/1")).json()
        assert got["definition"]["schema_version"] == 2
        assert got["plan_sha256"] == ok["plan_sha256"]


async def test_ai_attribution_counts_calls_and_unknown_tokens(
    make_env: Any, registered: None
) -> None:
    """ai_calls / ai_tokens come from ai.usage via the observatory's attribution (run id or
    one of the run's executions); unknown tokens make ai_tokens null, never 0."""
    async with make_env() as env:
        await _sync(env)
        await _publish(env, DIAMOND)
        rid = await _start(env, "rt.diamond")
        await _drain(env, rid)
        async with env.maker() as db:
            eid = await db.scalar(
                select(PluginExecution.id).where(PluginExecution.run_id == uuid.UUID(rid))
            )
        from app.models.ai import Usage

        def usage(**kw: Any) -> Usage:
            return Usage(agent="test", budget="business", model="m", outcome="ok", **kw)

        async with env.maker() as db, db.begin():
            db.add(usage(input_tokens=10, output_tokens=5, run_id=uuid.UUID(rid)))
        d = (await env.get("a", f"{R}/runs/{rid}")).json()
        assert (d["ai_calls"], d["ai_tokens"]) == (1, 15)
        async with env.maker() as db, db.begin():
            db.add(usage(tokens_known=False, cost_known=False, execution_id=eid))
        s = (await env.get("a", f"{R}/runs")).json()["items"][0]
        assert (s["ai_calls"], s["ai_tokens"]) == (2, None)


async def test_observatory_additions_keep_phase2_shapes(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, DIAMOND)
        rid = await _start(env, "rt.diamond")
        await _drain(env, rid)
        page = (await env.get("a", f"/api/v1/observatory/executions?run_id={rid}")).json()
        assert page["total"] == 4
        x = page["items"][0]
        # Phase 2 fields are unchanged; Phase 3 ones are added
        for name in ("id", "plugin_id", "status", "attempt", "python_only", "duration_ms"):
            assert name in x
        assert x["isolation"] == "inproc" and x["worker_id"] == "rt-w1"
        assert x["peak_memory_bytes"] is None and x["policy_violation_count"] == 0
        iso = (await env.get("a", "/api/v1/observatory/executions?isolation=runsc")).json()
        assert iso["total"] == 0
        detail = (await env.get("a", f"/api/v1/observatory/executions/{x['id']}")).json()
        assert detail["policy_violations"] == [] and "queued_at" in detail
        stats = (await env.get("a", "/api/v1/observatory/analytics")).json()
        rt = stats["runtime"]
        assert rt["by_isolation"] == {"inproc": 4}
        assert rt["peak_memory_max_bytes"] is None and rt["peak_memory_unmeasured"] == 4
        assert rt["policy_violation_executions"] == 0 and rt["isolation_refused"] == 0
        async with env.maker() as db:
            q = list(
                await db.scalars(
                    select(PluginExecution.queue_ms).where(PluginExecution.run_id == uuid.UUID(rid))
                )
            )
        assert rt["queue_unmeasured"] == sum(1 for v in q if v is None)
        assert stats["totals"]["executions"] == 4  # the Phase 2 block is unchanged


async def test_openapi_serves_the_runtime_paths_typed(make_env: Any) -> None:
    """The section 8 paths are in /api/openapi.json with typed responses, so the Astra
    hand-typed `RuntimePaths` can be swapped for generated types."""
    async with make_env() as env:
        schema = (await env.get("admin", "/api/openapi.json")).json()
    paths = {p: v for p, v in schema["paths"].items() if p.startswith(R)}
    assert set(paths) == {
        f"{R}/runs",
        f"{R}/runs/{{run_id}}",
        f"{R}/runs/{{run_id}}/events",
        f"{R}/runs/{{run_id}}/pause",
        f"{R}/runs/{{run_id}}/resume",
        f"{R}/runs/{{run_id}}/cancel",
        f"{R}/runs/{{run_id}}/retry",
        f"{R}/runs/{{run_id}}/steps/{{step_id}}/reconcile",
        f"{R}/workflows/{{workflow_id}}/versions/{{version}}/graph",
    }
    for path, methods in paths.items():
        for method, node in methods.items():
            content = node["responses"]["200"]["content"]["application/json"]["schema"]
            assert "$ref" in content, (method, path)
            assert node["x-ui"]["module"] == "runtime"
            if method == "post":
                names = {p["name"] for p in node["parameters"] if p["in"] == "header"}
                assert "Idempotency-Key" in names, path
    edge = schema["components"]["schemas"]["RuntimeEdge"]
    assert set(edge["properties"]) == {"from", "to"}
