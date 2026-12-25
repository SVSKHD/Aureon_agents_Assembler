"""Phase 4 demos A-G and the security refusals, over HTTP against PostgreSQL 17.

The real app (create_app), real logins (CSRF), the real built-in catalogue and published demo
workflows, the real approval engine (second-person approval with password re-auth) and the
real orchestrator worker (`run_once`). A model is never reached: AI-off paths run under
`forbid_model_calls`, and the two AI paths (an AI-designed workflow, a generated plugin) go
through the real BuilderAi and ClaudeGateway over a scripted FakeClaude client (a CONTROLLED
MOCK: the Anthropic credential of this environment is rejected).

Generated code is never executed: the generated plugin reaches `sandbox_validation_pending`
at most (gVisor is not installed; SANDBOX_ENABLED is false).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.ai.attribution import forbid_model_calls
from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway
from app.builder import composer
from app.builder.ai import BuilderAi
from app.builder.settings import BuilderSettings, set_builder_settings
from app.models.ai import Usage
from app.models.builder import BuilderAiCall, BuilderRequirementMapping
from app.models.orch import OrchStep, OrchTask
from app.models.plugins import PluginExecution, PluginVersion
from app.plugins import catalogue, demos, registry, workflows
from tests import test_finance_db as fin_db
from tests.fake_claude import FakeClaude, text_reply
from tests.graph_kit import tuned
from tests.test_builder_composer_db import DATASET_1, DATASET_2, _csv, _expected
from tests.test_builder_composer_unit import DEMO_B_PARAMS
from tests.test_builder_generator_unit import PLUGIN_PY, README, TESTS_PY
from tests.test_builder_resolver_db import (
    DEMO_A,
    DEMO_B,
    DEMO_D,
    DEMO_E,
    DEMO_G,
    PRODUCTS_CSV,
    TRADE,
)

make_env = fin_db.make_env
PASSWORD = fin_db.PASSWORD
pytestmark = pytest.mark.db

B = "/api/v1/builder"
KEY = "sk-ant-api03-" + "e" * 40
SECURITY_TESTS = (
    TESTS_PY
    + """

def test_security_missing_key():
    try:
        run({}, {})
    except PluginError as exc:
        assert exc.code == "invalid_input"
    else:
        raise AssertionError("expected PluginError")


def test_negative_wrong_type():
    try:
        run({"table": 3, "y": 1}, {})
    except PluginError as exc:
        assert exc.code == "invalid_input"
    else:
        raise AssertionError("expected PluginError")
"""
)


def _bs(**over: Any) -> BuilderSettings:
    base: dict[str, Any] = {"BUILDER_ENABLED": True}
    return BuilderSettings(_env_file=None, **{**base, **over})  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _builder_on() -> Iterator[None]:
    set_builder_settings(_bs())
    yield
    set_builder_settings(None)


class Api:
    def __init__(self, env: Any) -> None:
        self.env = env

    def post(self, who: str, path: str, body: Any = None, *, key: str | None = None,
             csrf: bool = True) -> Any:  # fmt: skip
        hdr = {"Idempotency-Key": key or f"k-{uuid.uuid4().hex}"}
        if csrf:
            hdr["x-csrf-token"] = self.env.csrf[who]
        return self.env.clients[who].post(path, json=body, headers=hdr)

    def get(self, who: str, path: str, **kw: Any) -> Any:
        return self.env.clients[who].get(path, **kw)


@pytest.fixture
async def api(make_env: Any) -> AsyncIterator[Api]:
    async with make_env() as env:
        catalogue.install(None)  # the real built-in catalogue
        s = tuned(env.app.state.settings)
        async with env.maker() as db:
            await registry.sync_catalogue(db, catalogue.current().specs(), actor="test")
            await db.commit()
        async with env.maker() as db:
            for wid in demos.DEFINITIONS_V2:
                await workflows.create_version(db, demos.definition_v2(wid), actor="test",
                                               settings=s)  # fmt: skip
            for wid in demos.DEFINITIONS:
                await workflows.create_version(db, demos.definition(wid), actor="test",
                                               settings=s)  # fmt: skip
            await db.commit()
        try:
            yield Api(env)
        finally:
            catalogue.install(None)
            env.app.state.builder_ai = None


async def _count(api: Api, model: Any) -> int:
    async with api.env.maker() as db:
        return int(await db.scalar(select(func.count()).select_from(model)) or 0)


async def _requirement(api: Api, who: str, text: str, params: dict[str, Any] | None = None,
                       ai_mode: str = "off") -> dict[str, Any]:  # fmt: skip
    r = await api.post(who, f"{B}/requirements",
                       {"text": text, "params": params or {}, "ai_mode": ai_mode})  # fmt: skip
    assert r.status_code == 201, r.text
    return dict(r.json())


async def _approve(api: Api, approval_id: str) -> dict[str, Any]:
    r = await api.post("admin", f"/api/v1/approvals/{approval_id}/approve",
                       {"password": PASSWORD})  # fmt: skip
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _run(api: Api, who: str, wid: str, version: int, inputs: dict[str, Any]) -> OrchTask:
    from app.workers.orchestrator import run_once

    r = await api.post(who, f"/api/v1/workflows/{wid}/versions/{version}/runs",
                       {"inputs": inputs})  # fmt: skip
    assert r.status_code == 201, r.text
    run_id = uuid.UUID(r.json()["run_id"])
    settings = tuned(api.env.app.state.settings)
    for _ in range(120):
        ran = await run_once(api.env.maker, settings, worker_id="p4-w", freefall=None)
        async with api.env.maker() as db:
            task = await db.get(OrchTask, run_id, populate_existing=True)
            assert task is not None
            if task.status in ("succeeded", "failed", "cancelled"):
                return task
        if not ran:
            import asyncio

            await asyncio.sleep(0.2)
    raise AssertionError("run did not finish")


async def _output(api: Api, task_id: uuid.UUID, key: str) -> dict[str, Any]:
    async with api.env.maker() as db:
        step = await db.scalar(
            select(OrchStep).where(OrchStep.task_id == task_id, OrchStep.step_key == key)
        )
        assert step is not None and step.output is not None, key
        row = await db.get(PluginExecution, uuid.UUID(step.output["execution_id"]))
        assert row is not None and row.output is not None
        return dict(row.output)


def _fake_ai(api: Api, replies: list[Any]) -> FakeClaude:
    """The real BuilderAi and ClaudeGateway over a scripted client (no network)."""
    b = _bs(BUILDER_AI_ENABLED=True, BUILDER_AI_BUDGET_USD=Decimal("5"))
    set_builder_settings(b)
    core = api.env.app.state.settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
    fake = FakeClaude(replies)
    gw = ClaudeGateway(core, PgUsageStore(api.env.maker), client=fake)
    api.env.app.state.builder_ai = BuilderAi(gw, settings=b, core_settings=core)
    return fake


# --------------------------------------------------------------------------- demo A


async def test_demo_a_product_comparison_reuses_an_approved_workflow_with_zero_ai(
    api: Api,
) -> None:
    with forbid_model_calls() as guard:
        req = await _requirement(api, "a", DEMO_A, {"products_csv": PRODUCTS_CSV})
        assert req["outcome"] == "reuse_workflow"
        res = req["resolution"]
        assert res["ai"]["needed"] is False and res["gaps"] == []
        top = res["workflows"][0]
        assert top["workflow_id"].startswith("demo.products") and top["via"] == "pattern"
        r = await api.post("a", f"{B}/requirements/{req['id']}/proposals", {"mode": "reuse"})
        assert r.status_code == 201, r.text
        p = r.json()
        assert (p["origin"], p["status"]) == ("reuse", "valid")
        assert p["reused_workflow_id"] == top["workflow_id"] and p["ai_calls"] == []
        task = await _run(api, "a", top["workflow_id"], top["version"], top["run_inputs"])
        assert task.status == "succeeded"
        # Reuse needs no approval: submitting it is refused.
        r = await api.post("a", f"{B}/proposals/{p['id']}/submit")
        assert r.status_code == 409 and r.json()["detail"]["code"] == "reuse_needs_no_approval"
    assert guard.count == 0
    assert await _count(api, Usage) == 0 and await _count(api, BuilderAiCall) == 0


# --------------------------------------------------------------------------- demo B


async def test_demo_b_compose_approve_publish_and_rerun_with_new_data_at_zero_tokens(
    api: Api,
) -> None:
    with forbid_model_calls() as guard:
        req = await _requirement(api, "a", DEMO_B, DEMO_B_PARAMS)
        assert req["outcome"] == "compose" and req["resolution"]["ai"]["needed"] is False
        r = await api.post("a", f"{B}/requirements/{req['id']}/proposals", {"mode": "compose"})
        assert r.status_code == 201, r.text
        p = r.json()
        assert (p["origin"], p["status"]) == ("compose", "valid"), p["compile"]["problems"]
        assert p["compile"]["ok"] and p["compile"]["python_only"] is True
        assert p["definition"]["budget"]["max_ai_calls"] == 0
        keys = {n["key"] for n in p["nodes"]}
        assert keys >= {"rank", "chart"} and keys & {"report", "artifact"}
        # The owner files the approval; the owner cannot approve it (not an admin).
        r = await api.post("a", f"{B}/proposals/{p['id']}/submit")
        assert r.status_code == 200, r.text
        sub = r.json()
        assert sub["approval_status"] == "pending" and sub["status"] == "submitted"
        r = await api.post("a", f"/api/v1/approvals/{sub['approval_request_id']}/approve",
                           {"password": PASSWORD})  # fmt: skip
        assert r.status_code == 403
        assert (await _approve(api, sub["approval_request_id"]))["status"] == "executed"
        p = (await api.get("a", f"{B}/proposals/{p['id']}")).json()
        assert p["status"] == "published" and p["approval_status"] == "executed"
        wid, ver = p["published_workflow_id"], p["published_version"]
        assert wid == sub["workflow_id_to_publish"] and wid.startswith("builder.")
        # The published definition is immutable and exactly what was approved.
        async with api.env.maker() as db:
            row = await workflows.get_version(db, wid, ver)
            # Exactly the approved definition, under the publish id the approval was bound to.
            assert row is not None
            from app.workflows.definition import WorkflowDefinitionV2, canonical_definition

            def canon(d: dict[str, Any]) -> dict[str, Any]:
                return canonical_definition(WorkflowDefinitionV2.model_validate({**d, "id": wid}))

            assert canon(row.definition) == canon(p["definition"])
            assert row.definition["id"] == wid
            maps = (await db.execute(select(BuilderRequirementMapping))).scalars().all()
            assert [(m.workflow_id, m.workflow_version) for m in maps] == [(wid, ver)]
        # Two runs with different data, the same definition, no model.
        for rows in (DATASET_1, DATASET_2):
            task = await _run(api, "a", wid, ver, {"data_csv": _csv(rows),
                                                    "rates": demos.RATES})  # fmt: skip
            assert task.status == "succeeded"
            ranked = (await _output(api, task.id, "rank"))["table"]["rows"]
            want = _expected(rows)
            assert {x["name"]: x["price_usd_rank"] for x in ranked} == {
                k: v[2] for k, v in want.items()
            }
    assert guard.count == 0 and await _count(api, Usage) == 0
    usage = (await api.get("a", f"{B}/usage")).json()
    assert usage["creation"]["calls"] == 0 and usage["execution"]["calls"] == 0
    assert usage["runs_counted"] == 2
    assert usage["execution"]["cost_usd"] == "0" and usage["execution"]["input_tokens"] == 0


# --------------------------------------------------------------------------- AI-designed


async def test_an_ai_designed_workflow_is_validated_approved_and_reruns_at_zero_tokens(
    api: Api,
) -> None:
    # A definition the model "returns": built from real plugins by the composer, so the
    # mock answer is a realistic, valid design. The model never chooses trust or limits.
    async with api.env.maker() as db:
        facts = await composer.load_plugin_facts(db)
    with forbid_model_calls():
        seed = await _requirement(api, "b", DEMO_B, DEMO_B_PARAMS)
    from app.builder.contracts import Resolution

    defn = composer.compose(Resolution.model_validate(seed["resolution"]),
                            params=DEMO_B_PARAMS, plugins=facts)  # fmt: skip
    assert defn is not None
    bad = dict(defn, steps=[*defn["steps"][:-1], dict(defn["steps"][-1], plugin="evil.x@1.0.0")])
    fake = _fake_ai(api, [
        text_reply(json.dumps({"definition": bad, "notes": "first try"}), input_tokens=900,
                   output_tokens=400),
        text_reply(json.dumps({"definition": defn, "notes": "fixed"}), input_tokens=950,
                   output_tokens=420),
    ])  # fmt: skip
    text = "plan a trip route and compute the rsi of the candles"  # novel: two domains
    req = await _requirement(api, "a", text, {}, ai_mode="allowed")
    assert req["resolution"]["ai"]["needed"] is True
    r = await api.post("a", f"{B}/requirements/{req['id']}/proposals", {"mode": "ai"})
    assert r.status_code == 201, r.text
    p = r.json()
    assert (p["origin"], p["status"]) == ("ai", "valid")
    assert len(fake.calls) == 2  # the invented plugin was refused and fed back once
    assert "unknown_plugin_version" in fake.calls[1]["messages"][0]["content"]
    calls = p["ai_calls"]
    # Both design attempts are attributed to the proposal they produced (the first answer
    # parsed but did not compile; it was fed back).
    assert [c["result"] for c in calls] == ["ok", "ok"] and [c["attempt"] for c in calls] == [1, 2]
    async with api.env.maker() as db:
        rows = (await db.execute(select(BuilderAiCall).order_by(BuilderAiCall.id))).scalars().all()
        assert [x.purpose for x in rows] == ["workflow_generation"] * 2
        assert all(x.usage_id is not None and x.input_tokens for x in rows)
        assert await db.scalar(select(func.count()).select_from(Usage)) == 2
    sub = (await api.post("a", f"{B}/proposals/{p['id']}/submit")).json()
    assert (await _approve(api, sub["approval_request_id"]))["status"] == "executed"
    p = (await api.get("a", f"{B}/proposals/{p['id']}")).json()
    usage_before = await _count(api, Usage)
    with forbid_model_calls() as guard:
        for rows_ in (DATASET_1, DATASET_2, DATASET_1):
            task = await _run(api, "a", p["published_workflow_id"], p["published_version"],
                              {"data_csv": _csv(rows_), "rates": demos.RATES})  # fmt: skip
            assert task.status == "succeeded"
    assert guard.count == 0 and await _count(api, Usage) == usage_before
    usage = (await api.get("a", f"{B}/usage")).json()
    assert usage["creation"]["calls"] == 2 and usage["creation"]["input_tokens"] == 1850
    assert usage["execution"]["calls"] == 0 and usage["runs_counted"] == 3
    # The same requirement again resolves to the published workflow through the requirement
    # mapping: AI is not needed, and asking for it is refused with no model call.
    req2 = await _requirement(api, "a", text, {}, ai_mode="allowed")
    res2 = req2["resolution"]
    assert res2["ai"]["needed"] is False
    assert res2["workflows"][0]["via"] == "mapping"
    assert res2["workflows"][0]["workflow_id"] == p["published_workflow_id"]
    r = await api.post("a", f"{B}/requirements/{req2['id']}/proposals", {"mode": "ai"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "ai_not_needed"
    assert len(fake.calls) == 2


# --------------------------------------------------------------------------- demo C


async def test_demo_c_missing_capability_generates_a_draft_that_stays_blocked(api: Api) -> None:
    fake = _fake_ai(api, [text_reply(json.dumps({
        "plugin_py": PLUGIN_PY, "tests_py": SECURITY_TESTS, "readme_md": README,
    }), input_tokens=1200, output_tokens=2400)])  # fmt: skip
    req = await _requirement(api, "admin", DEMO_D, {}, ai_mode="allowed")
    assert req["outcome"] == "capability_gap"
    gap = req["resolution"]["gaps"][0]
    assert gap["key"] == "text_sentiment" and gap["generation_allowed"] is True
    r = await api.post("admin", f"{B}/requirements/{req['id']}/gaps/{gap['key']}/spec", {})
    assert r.status_code == 201, r.text
    spec = r.json()
    assert spec["stage"] == "spec_ready" and spec["spec"]["permissions"] == []
    assert spec["spec"]["plugin_id"] == "gen.text_sentiment" and spec["files"] is None
    # The same spec again is not duplicated.
    again = await api.post("admin", f"{B}/requirements/{req['id']}/gaps/{gap['key']}/spec", {})
    assert again.status_code == 200 and again.json()["id"] == spec["id"]
    r = await api.post("admin", f"{B}/plugin-proposals/{spec['id']}/generate")
    assert r.status_code == 200, r.text
    g = r.json()
    assert len(fake.calls) == 1
    assert g["stage"] == "static_passed", g["static_report"]
    assert g["static_report"]["executable_tests"] == "blocked"
    assert g["static_report_verified"] is True
    m = g["manifest"]
    assert (m["trust"], m["creation_method"], m["network"], m["permissions"]) == (
        "untrusted", "ai_generated", "none", [])  # fmt: skip
    assert g["sandbox"]["available"] is False
    assert any("never executed" in x for x in g["blocked_reasons"])
    assert g["ai_calls"][0]["purpose"] == "capability_generation"
    assert g["ai_calls"][0]["input_tokens"] == 1200
    # A plain user cannot register; the admin registers an untrusted draft.
    r = await api.post("a", f"{B}/plugin-proposals/{g['id']}/register")
    assert r.status_code == 403  # admin-only, refused before anything is looked up
    r = await api.post("admin", f"{B}/plugin-proposals/{g['id']}/register")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["stage"] == "sandbox_validation_pending" and d["registry_lifecycle"] == "draft"
    # Activation and validation stay blocked.
    pv = f"/api/v1/plugins/{d['registry_plugin_id']}/versions/{d['registry_version']}"
    r = await api.post("admin", f"{pv}/activate", {"reason": "try"})
    assert r.status_code in (403, 409, 422), r.text
    r = await api.post("admin", f"{pv}/request-approval")
    assert r.status_code in (409, 422), r.text
    async with api.env.maker() as db:
        v = await registry.get_version(db, d["registry_plugin_id"], d["registry_version"])
        assert v is not None and v.lifecycle == "draft" and v.trust == "untrusted"
        assert await db.scalar(select(func.count()).select_from(PluginExecution).where(
            PluginExecution.plugin_id == d["registry_plugin_id"])) == 0  # fmt: skip


# --------------------------------------------------------------------------- demo D


async def test_demo_d_ai_disabled_supported_and_unsupported_make_zero_calls(api: Api) -> None:
    with forbid_model_calls() as guard:
        ok = await _requirement(api, "a", DEMO_B, DEMO_B_PARAMS)  # supported: composes
        r = await api.post("a", f"{B}/requirements/{ok['id']}/proposals", {"mode": "compose"})
        assert r.status_code == 201 and r.json()["status"] == "valid"
        gap = await _requirement(api, "a", DEMO_D)  # unsupported: a structured gap report
        assert gap["outcome"] == "capability_gap"
        ai = gap["resolution"]["ai"]
        assert ai["needed"] is True and ai["allowed"] is False
        assert ai["blocked_by"] == "request_ai_off"
        r = await api.post("a", f"{B}/requirements/{gap['id']}/proposals", {"mode": "ai"})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] in ("ai_refused", "ai_not_needed")
        spec = (await api.post("a", f"{B}/requirements/{gap['id']}/gaps/text_sentiment/spec",
                               {})).json()  # fmt: skip
        r = await api.post("a", f"{B}/plugin-proposals/{spec['id']}/generate")
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["ai_block"] == "request_ai_off"
        g = (await api.get("a", f"{B}/plugin-proposals/{spec['id']}")).json()
        assert g["stage"] == "spec_ready" and g["files"] is None
        status = (await api.get("a", f"{B}/status")).json()
        assert status["ai_block"] in ("builder_ai_disabled", "ai_not_configured")
    assert guard.count == 0 and await _count(api, Usage) == 0
    async with api.env.maker() as db:
        rows = (await db.execute(select(BuilderAiCall))).scalars().all()
        assert rows and all(x.result == "blocked" and x.usage_id is None for x in rows)


# --------------------------------------------------------------------------- demo E


async def test_demo_e_trading_research_identifies_gaps_and_refuses_execution(api: Api) -> None:
    with forbid_model_calls() as guard:
        res = (await _requirement(api, "a", DEMO_E))["resolution"]
        assert any(w["workflow_id"] == "demo.trading_research" for w in res["workflows"])
        assert {n["capability"] for n in res["needs"]} >= {"research.indicator.rsi",
                                                            "research.structure"}  # fmt: skip
        assert [g["key"] for g in res["gaps"]] == ["research_setup_evaluate"]
        trade = await _requirement(api, "a", TRADE)
        (g,) = trade["resolution"]["gaps"]
        assert g["generation_allowed"] is False and g["refusal"]
        assert trade["resolution"]["ai"]["needed"] is False
        r = await api.post("a", f"{B}/requirements/{trade['id']}/gaps/{g['key']}/spec", {})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "generation_not_allowed"
    assert guard.count == 0


# --------------------------------------------------------------------------- demo G


async def test_demo_g_variations_reuse_the_same_capability(api: Api) -> None:
    with forbid_model_calls() as guard:
        keys, wfs = set(), set()
        for text in DEMO_G:
            req = await _requirement(api, "a", text, {"products_csv": PRODUCTS_CSV})
            keys.add(req["requirement_key"])
            wfs.add(req["resolution"]["workflows"][0]["workflow_id"])
            assert req["resolution"]["ai"]["needed"] is False
    assert len(keys) == 1 and len(wfs) == 1 and guard.count == 0


# --------------------------------------------------------------------------- demo F


async def test_demo_f_security_refusals_fail_closed(api: Api) -> None:
    req = await _requirement(api, "a", DEMO_B, DEMO_B_PARAMS)
    rid = req["id"]
    # Another user (and an admin) cannot see or act on the row: 404.
    for who in ("b", "admin"):
        assert (await api.get(who, f"{B}/requirements/{rid}")).status_code == 404
        r = await api.post(who, f"{B}/requirements/{rid}/proposals", {"mode": "compose"})
        assert r.status_code == 404
    assert (await api.get("b", f"{B}/requirements")).json()["total"] == 0
    # CSRF and the Idempotency-Key are required.
    r = await api.post("a", f"{B}/requirements", {"text": "x"}, csrf=False)
    assert r.status_code == 403
    r = await api.env.clients["a"].post(f"{B}/requirements", json={"text": "x"},
                                        headers={"x-csrf-token": api.env.csrf["a"]})  # fmt: skip
    assert r.status_code == 422
    # Idempotency: a replay returns the same row; another body under the key is refused.
    k = "same-key-123"
    one = await api.post("a", f"{B}/requirements", {"text": DEMO_D}, key=k)
    two = await api.post("a", f"{B}/requirements", {"text": DEMO_D}, key=k)
    assert one.status_code == 201 and two.status_code == 200
    assert one.json()["id"] == two.json()["id"] and two.json()["created"] is False
    three = await api.post("a", f"{B}/requirements", {"text": DEMO_A}, key=k)
    assert three.status_code == 409
    # Model-controlled fields cannot be smuggled in.
    r = await api.post("a", f"{B}/requirements", {"text": "x", "trust": "trusted"})
    assert r.status_code == 422
    r = await api.post("a", f"{B}/requirements/{one.json()['id']}/gaps/text_sentiment/spec",
                       {"overrides": {"permissions": ["net.http"]}})  # fmt: skip
    assert r.status_code == 422
    # An edited definition with an invented plugin is invalid and cannot be submitted.
    p = (await api.post("a", f"{B}/requirements/{rid}/proposals", {"mode": "compose"})).json()
    r = await api.post("a", f"{B}/proposals/{p['id']}/revisions",
                       {"patch": {"set": {"steps.rank.plugin": "evil.exec@1.0.0"}}})  # fmt: skip
    if r.status_code == 201:
        bad = r.json()
        assert bad["status"] == "invalid"
        codes = {x["code"] for x in bad["compile"]["problems"]}
        assert codes & {"unknown_plugin_version", "bad_plugin_ref"}
        r = await api.post("a", f"{B}/proposals/{bad['id']}/submit")
        assert r.status_code == 409
    else:
        assert r.status_code == 422, r.text
    # Self-approval: an admin who files a request cannot approve it.
    areq = await _requirement(api, "admin", DEMO_B, DEMO_B_PARAMS)
    ap = (await api.post("admin", f"{B}/requirements/{areq['id']}/proposals",
                         {"mode": "compose"})).json()  # fmt: skip
    sub = (await api.post("admin", f"{B}/proposals/{ap['id']}/submit")).json()
    r = await api.post("admin", f"/api/v1/approvals/{sub['approval_request_id']}/approve",
                       {"password": PASSWORD})  # fmt: skip
    assert r.status_code == 403
    # A non-admin cannot register a generated plugin (even their own).
    spec = (await api.post("a", f"{B}/requirements/{one.json()['id']}/gaps/text_sentiment/spec",
                           {})).json()  # fmt: skip
    r = await api.post("a", f"{B}/plugin-proposals/{spec['id']}/register")
    assert r.status_code == 403
    # Disabled builder answers 503 (status stays readable).
    set_builder_settings(_bs(BUILDER_ENABLED=False))
    assert (await api.get("a", f"{B}/requirements")).status_code == 503
    assert (await api.get("a", f"{B}/status")).status_code == 200
    # Nothing ran untrusted code; no generated plugin is active.
    async with api.env.maker() as db:
        active_gen = await db.scalar(
            select(func.count())
            .select_from(PluginVersion)
            .where(PluginVersion.plugin_id.like("gen.%"), PluginVersion.lifecycle == "active")
        )
        assert active_gen == 0
