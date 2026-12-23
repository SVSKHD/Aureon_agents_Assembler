# ruff: noqa: F811  (the shared `registered` fixture is imported, then requested by name)
"""Regression tests for the Phase 2 review findings on the HTTP surface: discovery reuse is
scoped to the caller, analytics read AI assistance and tokens from ai.usage, unknown tokens
are null, lifecycle actors are admin-only, test evidence carries no absolute paths, concurrent
starts with one Idempotency-Key, OpenAPI names and enums."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.ai import Usage
from app.orchestrator.scopes import scopes_for_role
from app.plugins import executor
from app.plugins.contract import ExecutionRequest, PermissionContext
from tests import test_finance_db as fin_db
from tests.test_plugins_api_db import WF, _register, registered  # noqa: F401  (fixture)

make_env = fin_db.make_env

pytestmark = pytest.mark.db


async def _run(env: Any, who: str, ref: str, inputs: dict[str, Any]) -> uuid.UUID:
    pid, ver = ref.split("@")
    req = ExecutionRequest(
        correlation_id=uuid.uuid4(),
        plugin_id=pid,
        plugin_version=ver,
        inputs=inputs,
        permission=PermissionContext(user_id=env.ids[who], scopes=scopes_for_role("user")),
        idempotency_key=f"k-{uuid.uuid4()}",
    )
    res = await executor.execute(env.app.state.sessionmaker, req)
    assert res.status == "succeeded", res
    return res.execution_id


async def test_discovery_reuse_is_scoped_to_the_caller(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        await _register(env)
        for _ in range(2):  # user a runs the OLDER version twice
            await _run(env, "a", "test.text.upper@1.0.0", {"text": "x"})
        url = "/api/v1/plugins/discover?capability=text.transform.upper"

        def view(body: list[dict[str, Any]]) -> list[tuple[str, int]]:
            return [(m["version"], m["reuse_runs"]) for m in body]

        a = view((await env.get("a", url)).json())
        b = view((await env.get("b", url)).json())
        admin = view((await env.get("admin", url)).json())
    # a's own runs count and lift 1.0.0 to the top; b sees nothing of a's activity (and the
    # default order: newest version first); the admin sees everyone's.
    assert a == [("1.0.0", 2), ("1.1.0", 0)]
    assert b == [("1.1.0", 0), ("1.0.0", 0)]
    assert admin == [("1.0.0", 2), ("1.1.0", 0)]


async def test_analytics_follow_ai_usage_and_tokens_are_known_only(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _register(env)
        e1 = await _run(env, "a", "test.text.upper@1.0.0", {"text": "x"})
        await _run(env, "a", "test.text.count@1.0.0", {"text": "x y"})
        before = (await env.get("a", "/api/v1/observatory/analytics")).json()
        assert before["totals"]["python_only"] == 2 and before["totals"]["ai_assisted"] == 0
        maker: async_sessionmaker[Any] = env.app.state.sessionmaker
        async with maker() as db:  # attributed AFTER the execution finished (late settle)
            db.add_all(
                [
                    Usage(agent="t", budget="chat", model="m", outcome="ok", execution_id=e1,
                          input_tokens=100, output_tokens=20, cache_read_tokens=5,
                          cache_write_tokens=1, tokens_known=True),
                    Usage(agent="t", budget="chat", model="m", outcome="ok", execution_id=e1,
                          input_tokens=0, output_tokens=0, tokens_known=False),
                ]
            )  # fmt: skip
            await db.commit()
        after = (await env.get("a", "/api/v1/observatory/analytics")).json()
        calls = (await env.get("a", "/api/v1/observatory/ai-calls")).json()["items"]
        snap = (await env.get("a", f"/api/v1/observatory/executions/{e1}")).json()
    assert after["totals"]["python_only"] == 1 and after["totals"]["ai_assisted"] == 1
    assert after["ai_dependency_ratio"] == 0.5
    assert after["ai_tokens"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 5,
        "cache_write_tokens": 1,
        "unknown_token_calls": 1,
    }
    unknown = next(c for c in calls if not c["tokens_known"])
    known = next(c for c in calls if c["tokens_known"])
    assert unknown["input_tokens"] is None and unknown["output_tokens"] is None
    assert unknown["cache_read_tokens"] is None and known["input_tokens"] == 100
    assert snap["python_only"] is True  # the stored at-finish snapshot is unchanged


async def test_lifecycle_actor_is_admin_only_and_evidence_has_no_absolute_paths(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _register(env)
        maker: async_sessionmaker[Any] = env.app.state.sessionmaker
        async with maker() as db:
            await db.execute(
                text(
                    "UPDATE plugins.plugin_versions SET test_evidence = CAST(:ev AS jsonb) "
                    "WHERE plugin_id = 'test.text.upper' AND version = '1.0.0'"
                ),
                {"ev": '{"kind": "pytest", "tests": ["/srv/secret/repo/tests/test_a.py::t1",'
                       ' "tests/test_b.py::t2"]}'},
            )  # fmt: skip
            await db.commit()
        url = "/api/v1/plugins/test.text.upper/versions/1.0.0"
        user = (await env.get("a", url)).json()
        admin = (await env.get("admin", url)).json()
    assert user["lifecycle"]["changed_by"] is None
    assert admin["lifecycle"]["changed_by"] == "system:registration"
    assert user["test_evidence"]["tests"] == ["test_a.py::t1", "tests/test_b.py::t2"]
    assert "/srv/" not in str(admin["test_evidence"])


async def test_concurrent_starts_with_one_key_return_one_run(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _register(env)
        url = f"/api/v1/workflows/{WF['id']}/versions"
        assert (await env.send("admin", "POST", url, json=WF)).status_code == 201
        run_url = f"{url}/1/runs"
        hdr = {"x-csrf-token": env.csrf["a"], "Idempotency-Key": "race-key-0001"}
        for _ in range(3):  # a few rounds: the race window is small
            hdr["Idempotency-Key"] = f"race-{uuid.uuid4().hex[:12]}"
            r1, r2 = await asyncio.gather(
                env.clients["a"].post(run_url, json={}, headers=hdr),
                env.clients["a"].post(run_url, json={}, headers=hdr),
            )
            assert sorted([r1.status_code, r2.status_code]) == [200, 201], (r1.text, r2.text)
            assert r1.json()["run_id"] == r2.json()["run_id"]
        other = await env.clients["a"].post(
            run_url, json={"inputs": {"upper": {"text": "different"}}}, headers=hdr
        )
    assert other.status_code == 409
    assert other.json()["detail"]["code"] == "idempotency_conflict"
    assert other.json()["detail"]["detail"]


async def test_openapi_names_are_unique_and_enums_are_typed(make_env: Any) -> None:
    async with make_env() as env:
        schema = (await env.get("admin", "/api/openapi.json")).json()
    names = set(schema["components"]["schemas"])
    # Phase 2 introduced no disambiguated (colliding) names; older collisions are not ours.
    phase2 = [n for n in names if n.startswith("app__") and ("__plugins__" in n or
              n.endswith(("__WorkflowOut", "__WorkflowSummaryOut")))]  # fmt: skip
    assert phase2 == [], phase2
    assert {"WorkflowOut", "WorkflowSummaryOut"} <= names  # github_actions keeps its name
    comp = schema["components"]["schemas"]
    brief = comp["PluginVersionBrief"]["properties"]
    assert "active" in brief["lifecycle"]["enum"] and "inproc" in brief["execution_mode"]["enum"]
    assert set(comp["ExecutionSummaryOut"]["properties"]["status"]["enum"]) == {
        "running", "succeeded", "failed", "timed_out", "refused", "cancelled"
    }  # fmt: skip
    tokens = comp["AiCallOut"]["properties"]["input_tokens"]
    assert {"type": "null"} in tokens["anyOf"]


async def test_refused_calls_count_running_is_not_ran_and_filter_is_live(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _register(env)
        e1 = await _run(env, "a", "test.text.upper@1.0.0", {"text": "x"})
        e2 = await _run(env, "a", "test.text.count@1.0.0", {"text": "x y"})
        maker: async_sessionmaker[Any] = env.app.state.sessionmaker
        async with maker() as db:
            # a model refusal is a real, billed call attributed to e1
            db.add(Usage(agent="t", budget="chat", model="m", outcome="refused", execution_id=e1,
                         input_tokens=7, output_tokens=1, tokens_known=True))  # fmt: skip
            # e2 still running (e.g. a worker mid-flight): not part of the ratio denominator
            await db.execute(
                text(
                    "UPDATE plugins.executions SET status='running', finished_at=NULL WHERE id=:i"
                ),
                {"i": e2},
            )
            await db.commit()
        a = (await env.get("a", "/api/v1/observatory/analytics")).json()
        ai_only = (await env.get("a", "/api/v1/observatory/executions?python_only=false")).json()
        py_only = (await env.get("a", "/api/v1/observatory/executions?python_only=true")).json()
    assert a["ai_calls"] == 1 and a["ai_tokens"]["input_tokens"] == 7
    assert a["totals"]["ai_assisted"] == 1 and a["totals"]["python_only"] == 0
    assert a["ai_dependency_ratio"] == 1.0  # 1 of 1 finished; the running one is not counted
    assert [x["id"] for x in ai_only["items"]] == [str(e1)]  # live, not the stored snapshot
    assert str(e1) not in [x["id"] for x in py_only["items"]]
