"""HTTP surface of /api/v1/plugins, /api/v1/workflows, /api/v1/observatory: roles, CSRF,
ownership (404 for other users' data), typed responses, no raw inputs or secrets."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.plugins import catalogue, registry
from tests import test_finance_db as fin_db
from tests import test_plugins_kit as kit

make_env = fin_db.make_env

pytestmark = pytest.mark.db

WF = {
    "id": "demo.api_flow",
    "title": "API flow",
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
    catalogue.install(catalogue.Catalogue(kit.ALL))
    engine = create_async_engine(db_clean)
    try:
        yield None
    finally:
        catalogue.install(None)
        await engine.dispose()


async def _register(env: Any) -> None:
    maker: async_sessionmaker[Any] = env.app.state.sessionmaker
    async with maker() as db:
        await registry.sync_catalogue(db, kit.ALL, actor="test")
        await db.commit()


async def _drain(env: Any) -> None:
    from app.workers.orchestrator import run_once

    for _ in range(8):
        await run_once(env.app.state.sessionmaker, env.app.state.settings, worker_id="w",
                       freefall=None)  # fmt: skip


async def test_catalogue_reads_for_users_and_lifecycle_for_admins(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _register(env)
        page = (await env.get("a", "/api/v1/plugins?capability=text")).json()
        ids = [p["id"] for p in page["items"]]
        assert "test.text.upper" in ids and "test.math.sum" not in ids
        upper = next(p for p in page["items"] if p["id"] == "test.text.upper")
        assert upper["latest_active_version"] == "1.1.0" and upper["version_count"] == 2

        detail = (await env.get("a", "/api/v1/plugins/test.text.upper/versions/1.0.0")).json()
        assert detail["provenance"]["source_ref"] is None  # admin only
        assert detail["lifecycle"]["state"] == "active" and detail["input_schema"]["properties"]
        admin_detail = (
            await env.get("admin", "/api/v1/plugins/test.text.upper/versions/1.0.0")
        ).json()
        assert admin_detail["provenance"]["source_ref"].startswith("tests.test_plugins_kit:")
        assert "def upper" not in str(admin_detail)  # never source code

        url = "/api/v1/plugins/test.text.count/versions/1.0.0/lifecycle"
        body = {"to": "deprecated", "reason": "replaced by 2.0"}
        assert (await env.send("a", "POST", url, json=body)).status_code == 403
        no_csrf = await env.clients["admin"].post(url, json=body)
        assert no_csrf.status_code == 403
        ok = await env.send("admin", "POST", url, json=body)
        assert ok.status_code == 200 and ok.json()["lifecycle"]["state"] == "deprecated"
        bad = await env.send("admin", "POST", url, json={"to": "draft", "reason": "nope"})
        assert bad.status_code == 409 and bad.json()["detail"]["code"] == "illegal_lifecycle_move"

        found = (
            await env.get("a", "/api/v1/plugins/discover?accepts_schema_of=test.text.upper@1.0.0")
        ).json()
        refs = [f"{m['plugin_id']}@{m['version']}" for m in found]
        assert "test.text.count@1.0.0" in refs and "test.scoped.read@1.0.0" not in refs
        assert (await env.get("a", "/api/v1/plugins/nope.none")).status_code == 404


async def test_workflow_versions_admin_runs_owned_and_observatory_scoped(
    make_env: Any, registered: None
) -> None:
    async with make_env() as env:
        await _register(env)
        url = f"/api/v1/workflows/{WF['id']}/versions"
        assert (await env.send("a", "POST", url, json=WF)).status_code == 403
        created = await env.send("admin", "POST", url, json=WF)
        assert created.status_code == 201, created.text
        assert created.json()["version"] == 1 and created.json()["created"] is True
        assert (await env.send("admin", "POST", url, json=WF)).status_code == 200

        run_url = f"{url}/1/runs"
        no_key = await env.send("a", "POST", run_url, json={})
        assert no_key.status_code == 422
        hdr = {"x-csrf-token": env.csrf["a"], "Idempotency-Key": "run-api-0001"}
        no_csrf = await env.clients["a"].post(
            run_url, json={}, headers={"Idempotency-Key": "k" * 8}
        )
        assert no_csrf.status_code == 403
        run = await env.clients["a"].post(run_url, json={}, headers=hdr)
        assert run.status_code == 201, run.text
        again = await env.clients["a"].post(run_url, json={}, headers=hdr)
        assert again.status_code == 200 and again.json()["run_id"] == run.json()["run_id"]
        rid, corr = run.json()["run_id"], run.json()["correlation_id"]

        await _drain(env)

        detail = await env.get("a", f"/api/v1/observatory/runs/{rid}")
        assert detail.status_code == 200
        d = detail.json()
        assert d["run"]["status"] == "succeeded" and len(d["executions"]) == 2
        assert d["ai_totals"]["calls"] == 0
        assert any(e["event"] == "plugin_execution_finished" for e in d["events"])

        trace = (await env.get("a", f"/api/v1/observatory/traces/{corr}")).json()
        assert trace["parent_links_complete"] is True and len(trace["executions"]) == 2

        eid = d["executions"][0]["id"]
        ex = (await env.get("a", f"/api/v1/observatory/executions/{eid}")).json()
        assert "input_preview" in ex and "inputs" not in ex

        # Another user sees none of it; the admin sees all of it.
        for path in (
            f"/api/v1/observatory/runs/{rid}",
            f"/api/v1/observatory/traces/{corr}",
            f"/api/v1/observatory/executions/{eid}",
        ):
            assert (await env.get("b", path)).status_code == 404, path
            assert (await env.get("admin", path)).status_code == 200, path
        assert (await env.get("b", "/api/v1/observatory/executions")).json()["total"] == 0
        assert (await env.get("b", "/api/v1/observatory/runs")).json()["total"] == 0
        b_stats = (await env.get("b", "/api/v1/observatory/analytics")).json()
        assert b_stats["scope"] == "own" and b_stats["totals"]["executions"] == 0

        stats = (await env.get("a", "/api/v1/observatory/analytics")).json()
        assert stats["totals"]["python_only"] == 2 and stats["ai_dependency_ratio"] == 0
        assert stats["estimated_avoided_ai_calls"]["label"] == "estimate"
        admin_stats = (await env.get("admin", "/api/v1/observatory/analytics")).json()
        assert admin_stats["scope"] == "all"
        usage = (await env.get("a", "/api/v1/plugins/usage")).json()
        assert {u["plugin_id"] for u in usage} == {"test.text.upper", "test.text.count"}
        assert (await env.get("a", "/api/v1/observatory/ai-calls")).json()["total"] == 0


async def test_signed_out_requests_are_refused(make_env: Any, registered: None) -> None:
    async with make_env() as env:
        from httpx import ASGITransport, AsyncClient

        anon = AsyncClient(transport=ASGITransport(app=env.app), base_url="https://test")
        try:
            for path in (
                "/api/v1/plugins",
                "/api/v1/workflows",
                "/api/v1/observatory/runs",
                "/api/v1/observatory/analytics",
            ):
                assert (await anon.get(path)).status_code == 401, path
        finally:
            await anon.aclose()


async def test_openapi_has_typed_responses_for_every_new_path(make_env: Any) -> None:
    async with make_env() as env:
        schema = (await env.get("admin", "/api/openapi.json")).json()
    prefixes = ("/api/v1/plugins", "/api/v1/workflows", "/api/v1/observatory")
    paths = {p: v for p, v in schema["paths"].items() if p.startswith(prefixes)}
    assert len(paths) >= 15
    for path, methods in paths.items():
        for method, node in methods.items():
            ok = node["responses"].get("200") or node["responses"].get("201")
            content = ok["content"]["application/json"]["schema"]
            assert "$ref" in content or content.get("type") == "array", (method, path)
            assert node["x-ui"]["module"] in ("plugins", "workflows", "observatory")
