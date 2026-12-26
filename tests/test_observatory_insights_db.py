"""Phase 5, Workstream D: the Observatory's operations, attention, failures, recommendations
and the per-workflow AI switch, through the API against the test database.

The AI switch is proven with the graph kit's `test.graph.model_call` plugin, which reaches the
same model-call guard as the gateway: with AI switched off the run is Python-only and the step
fails with `python_only_model_call`. No real model is called anywhere: AI usage rows are
inserted as the gateway's accounting would write them. Also covers migration 0057's
keep_data downgrade."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ai import Usage
from app.models.auth import AuditEvent
from app.models.orch import OrchStep, OrchTask
from app.plugins import catalogue
from tests import graph_kit as gk
from tests import test_finance_db as fin_db
from tests.conftest import TEST_DATABASE_URL
from tests.test_runtime_api_db import _drain, _publish, _start, _sync

make_env = fin_db.make_env
pytestmark = pytest.mark.db
ROOT = Path(__file__).resolve().parents[1]
OBS = "/api/v1/observatory"

PROBE = gk.definition(
    "obs.probe",
    [
        gk.step("first", "test.graph.add", inputs={"x": 1, "y": 2}),
        gk.step("ask", "test.graph.model_call", depends_on=["first"], inputs={"x": 4}),
    ],
    python_only=False,
)
PLAIN = gk.definition(
    "obs.plain", [gk.step("only", "test.graph.add", inputs={"x": 1, "y": 1})], python_only=False
)
FAILING = gk.definition("obs.failing", [gk.step("boom", "test.graph.fail", inputs={"x": 1})])


@pytest.fixture
async def registered(db_clean: str) -> AsyncIterator[None]:
    catalogue.install(catalogue.Catalogue(gk.ALL_SPECS))
    gk.FLAKY.clear()
    try:
        yield None
    finally:
        catalogue.install(None)


async def _switch(env: Any, who: str, wid: str, on: bool, reason: str = "") -> Any:
    return await env.send(
        who, "PUT", f"{OBS}/workflows/{wid}/ai-policy", json={"ai_enabled": on, "reason": reason}
    )


async def test_ai_switch_makes_new_runs_python_only(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, PROBE)
        pol = (await env.get("a", f"{OBS}/workflows/obs.probe/ai-policy")).json()
        assert pol["ai_enabled"] is True and pol["effective_new_runs"] == "ai_allowed"
        assert pol["latest_version_python_only"] is False
        assert (await env.get("a", f"{OBS}/workflows/nope.none/ai-policy")).status_code == 404

        # Allowed: the model-call guard lets the probe through.
        allowed = await _start(env, "obs.probe")
        assert (await _drain(env, allowed)).status == "succeeded"

        assert (await _switch(env, "a", "obs.probe", False)).status_code == 403
        r = await _switch(env, "admin", "obs.probe", False, "cost review")
        assert r.status_code == 200, r.text
        assert r.json()["effective_new_runs"] == "python_only"
        assert r.json()["reason"] == "cost review"

        blocked = await _start(env, "obs.probe")
        task = await _drain(env, blocked)
        assert task.status == "failed" and task.python_only
        async with env.maker() as db:
            ask = await db.scalar(
                select(OrchStep).where(
                    OrchStep.task_id == uuid.UUID(blocked), OrchStep.name == "ask"
                )
            )
            assert ask is not None and ask.error_code == "python_only_model_call"
            events = list(
                await db.scalars(
                    select(AuditEvent).where(AuditEvent.event_type == "workflow_ai_policy_set")
                )
            )
        assert len(events) == 1 and events[0].details["was_enabled"] is True

        ops = (await env.get("a", f"{OBS}/runs/{blocked}/operations")).json()
        assert ops["python_only"] and ops["ai_switched_off"]
        first = ops["operations"][0]
        assert first["kind"] == "python" and "switched off" in first["explanation"]
        # The run created before the switch keeps its own setting.
        old = (await env.get("a", f"{OBS}/runs/{allowed}/operations")).json()
        assert not old["python_only"] and not old["ai_switched_off"]

        # Back on: the version's own setting applies again.
        assert (await _switch(env, "admin", "obs.probe", True)).json()["ai_enabled"] is True
        again = await _start(env, "obs.probe")
        assert (await _drain(env, again)).status == "succeeded"


async def test_operations_explain_ai_and_unknown_cost(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, PLAIN)
        rid = await _start(env, "obs.plain")
        await _drain(env, rid)
        async with env.maker() as db, db.begin():
            step = await db.scalar(select(OrchStep).where(OrchStep.task_id == uuid.UUID(rid)))
            assert step is not None
            db.add(
                Usage(
                    agent="plugin", budget="reserve", model="claude-haiku-5-5", outcome="error",
                    run_id=uuid.UUID(rid), step_id=step.id, workflow_id="obs.plain",
                    purpose="unstructured_interpretation", necessity="replaceable",
                    category="workflow", tokens_known=False, cost_known=False,
                )
            )  # fmt: skip
        ops = (await env.get("a", f"{OBS}/runs/{rid}/operations")).json()
        assert ops["counts"] == {"python": 0, "ai": 1, "not_run": 0, "unknown": 0}
        (op,) = ops["operations"]
        assert op["kind"] == "ai" and "unstructured_interpretation" in op["explanation"]
        assert "deterministic Python implementation" in op["explanation"]
        (call,) = op["ai_calls"]
        assert call["cost_usd"] is None and call["input_tokens"] is None  # unknown, not 0
        assert op["ai_totals"]["cost_unknown_calls"] == 1
        # Another user's run is not visible.
        assert (await env.get("b", f"{OBS}/runs/{rid}/operations")).status_code == 404

        recs = (await env.get("a", f"{OBS}/recommendations")).json()
        rep = [r for r in recs if r["rule"] == "replaceable_calls"]
        assert len(rep) == 1 and rep[0]["ai_calls"] == 1 and rep[0]["cost_unknown_calls"] == 1
        assert rep[0]["cost_known_usd"] == "0"
        # B owns none of these rows.
        assert (await env.get("b", f"{OBS}/recommendations")).json() == []


async def test_unused_ai_allowance_until_switched_off(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, PLAIN)
        for _ in range(2):
            await _drain(env, await _start(env, "obs.plain"))
        recs = (await env.get("a", f"{OBS}/recommendations")).json()
        (rec,) = [r for r in recs if r["rule"] == "unused_ai_allowance"]
        assert rec["workflow_id"] == "obs.plain" and rec["runs"] == 2 and rec["ai_calls"] == 0
        await _switch(env, "admin", "obs.plain", False)
        recs = (await env.get("a", f"{OBS}/recommendations")).json()
        assert not [r for r in recs if r["rule"] == "unused_ai_allowance"]


async def test_attention_and_failures(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _sync(env)
        await _publish(env, FAILING)
        await _publish(env, PLAIN)
        bad = await _start(env, "obs.failing")
        assert (await _drain(env, bad)).status == "failed"
        held = await _start(env, "obs.plain")
        hdr = {"x-csrf-token": env.csrf["a"], "Idempotency-Key": f"k-{uuid.uuid4().hex}"}
        r = await env.clients["a"].post(f"/api/v1/runtime/runs/{held}/pause", headers=hdr)
        assert r.status_code == 200, r.text

        att = (await env.get("a", f"{OBS}/attention")).json()
        assert {(a["run"]["id"], a["reason"]) for a in att} == {(bad, "failed"), (held, "paused")}
        assert (await env.get("b", f"{OBS}/attention")).json() == []
        assert {a["run"]["id"] for a in (await env.get("admin", f"{OBS}/attention")).json()} == {
            bad,
            held,
        }

        groups = (await env.get("a", f"{OBS}/failures")).json()
        (g,) = groups
        assert g["workflow_id"] == "obs.failing" and g["plugin_id"] == "test.graph.fail"
        assert g["count"] >= 1 and g["sample_run_ids"] == [bad]
        assert (await env.get("b", f"{OBS}/failures")).json() == []
        async with env.maker() as db:
            t = await db.get(OrchTask, uuid.UUID(bad))
            assert t is not None and t.status == "failed"


# --- migration 0057 ---------------------------------------------------------------------------


def _psql(url: str, sql: str) -> str:
    out = subprocess.run(
        ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", url, "-c", sql],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return out.stdout.strip()


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url, "MIGRATIONS_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=600,
    )  # fmt: skip


@pytest.fixture
def scratch() -> Iterator[str]:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    server = TEST_DATABASE_URL.replace("+asyncpg", "").rsplit("/", 1)[0]
    name = f"aureon_d_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    _psql(f"{server}/postgres", f'CREATE DATABASE "{name}"')
    try:
        yield TEST_DATABASE_URL.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _psql(f"{server}/postgres", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_downgrade_keeps_data(scratch: str) -> None:
    pg = scratch.replace("+asyncpg", "")
    up = _alembic(scratch, "upgrade", "0057")
    assert up.returncode == 0, up.stderr[-3000:]
    _psql(pg, "INSERT INTO orch.workflows (id, title, created_by) VALUES ('obs.d', 'd', 't')")
    _psql(pg, "INSERT INTO orch.workflow_ai_policies (workflow_id, ai_enabled) "
              "VALUES ('obs.d', false)")  # fmt: skip

    refused = _alembic(scratch, "downgrade", "0056")
    assert refused.returncode != 0 and "refusing to drop it" in refused.stderr
    assert _psql(pg, "SELECT version_num FROM public.aureon_alembic_version") == "0057"
    assert _psql(pg, "SELECT ai_enabled FROM orch.workflow_ai_policies") == "f"

    _psql(pg, "DELETE FROM orch.workflow_ai_policies")
    down = _alembic(scratch, "downgrade", "0056")
    assert down.returncode == 0, down.stderr[-3000:]
    assert _psql(pg, "SELECT to_regclass('orch.workflow_ai_policies') IS NULL") == "t"
    again = _alembic(scratch, "upgrade", "head")
    assert again.returncode == 0, again.stderr[-3000:]


def test_known_cost_is_decimal_text() -> None:
    """Money crosses the API as a decimal string (pydantic's Decimal), never a float."""
    from app.schemas.observatory import AiRecommendationOut

    r = AiRecommendationOut(
        rule="replaceable_calls", workflow_id=None, purpose="other", title="t", detail="d",
        ai_calls=1, cost_known_usd=Decimal("0.0100"), cost_unknown_calls=0, plugin=None,
        runs=None,
    )  # fmt: skip
    assert r.model_dump(mode="json")["cost_known_usd"] == "0.0100"
