"""Workstream B on the REAL built-in catalogue (registered in Postgres):

* validate_definition: demo definitions pass; malicious / invalid proposals are refused with
  specific codes; a generated draft step is `blocked`, not invalid;
* Demo B: compose -> validate -> publish (workflows.create_version) -> two runs on two
  different datasets through the real worker, zero model calls, zero ai.usage rows;
* the designer loop with FakeBuilderAi: compiler feedback, refusal, AI off, duplicate reuse.
"""

from __future__ import annotations

import copy
import csv
import io
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.attribution import forbid_model_calls
from app.builder import composer, designer
from app.builder.ai_types import BuilderAiRefused
from app.builder.contracts import AiBlock, AiMode, Outcome, ProposalStatus
from app.builder.settings import BuilderSettings
from app.core.config import Settings
from app.models.ai import Usage
from app.models.auth import User
from app.models.builder import BuilderRequirement, BuilderWorkflowProposal
from app.models.orch import OrchStep
from app.models.plugins import PluginExecution
from app.plugins import catalogue, demos, workflows
from app.plugins.contract import (
    Category,
    CreationMethod,
    ExecutionMode,
    PluginSpec,
    Provenance,
    Security,
    Strict,
    Trust,
)
from tests import test_plugins_kit as kit
from tests.builder_fakes import FakeBuilderAi
from tests.graph_kit import drain, tuned
from tests.test_builder_composer_unit import DEMO_B_PARAMS, DEMO_B_TAGS, resolution

pytestmark = pytest.mark.db

BS = BuilderSettings(BUILDER_AI_MAX_ATTEMPTS=3)


class SentIn(Strict):
    text: str


class SentOut(Strict):
    score: float


GEN_SPEC = PluginSpec(
    plugin_id="gen.text_sentiment",
    name="Text sentiment (generated)",
    description="A generated draft capability.",
    version="0.1.0",
    category=Category.text,
    capabilities=frozenset({"text.sentiment"}),
    input_model=SentIn,
    output_model=SentOut,
    handler=None,
    execution_mode=ExecutionMode.sandbox,
    security=Security(trust=Trust.untrusted),
    provenance=Provenance(creation_method=CreationMethod.ai_generated, author="builder"),
)


class BCtx:
    def __init__(self, maker: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self.maker = maker
        self.settings = settings
        self.user_id: uuid.UUID = uuid.uuid4()


@pytest.fixture
async def bctx(db_clean: str, settings: Settings) -> AsyncIterator[BCtx]:
    from app.auth.security import hash_password
    from app.plugins import registry

    engine = create_async_engine(db_clean, pool_size=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    catalogue.install(None)
    ctx = BCtx(maker, tuned(settings, ORCH_TASK_MAX_STEPS=32))
    async with maker() as db, db.begin():
        u = User(email="builder@test.local", password_hash=hash_password(kit.PASSWORD), role_id=2)
        db.add(u)
        await db.flush()
        ctx.user_id = u.id
    async with maker() as db:
        await registry.sync_catalogue(db, catalogue.current().specs(), actor="test")
        await registry.sync_catalogue(db, [GEN_SPEC], actor="test")  # a generated draft
        await db.commit()
    try:
        yield ctx
    finally:
        catalogue.install(None)
        await engine.dispose()


async def _validate(ctx: BCtx, defn: Any, **kw: Any) -> Any:
    async with ctx.maker() as db:
        return await composer.validate_definition(db, defn, settings=ctx.settings, **kw)


def _codes(report: Any) -> set[str]:
    return {p.code for p in report.problems}


def _products() -> dict[str, Any]:
    return copy.deepcopy(demos.PRODUCTS_V2_DEF)


# --------------------------------------------------------------------------- validation


async def test_demo_definitions_validate(bctx: BCtx) -> None:
    rep = await _validate(bctx, demos.PRODUCTS_V2_DEF)
    assert rep.ok, rep.problems
    assert rep.plan_sha256 and rep.definition_sha256 and rep.python_only is True
    assert "data.csv.parse@1.0.0" in rep.plugins and rep.side_effects["artifact"] == "artifact"
    assert rep.levels[0] == ["ingest"] and rep.permissions == [] and rep.blocked_steps == []
    for wid in (demos.FLIGHTS_V2, demos.TRADING_V2):
        # published Phase 3 demos: valid under the engine rules ...
        rep = await _validate(bctx, demos.DEFINITIONS_V2[wid], builder_policy=False)
        assert rep.ok, (wid, rep.problems)
        # ... but a builder proposal must also bound its wall time
        rep = await _validate(bctx, demos.DEFINITIONS_V2[wid])
        assert _codes(rep) == {"budget_missing"}


def _with_step(defn: dict[str, Any], key: str, **changes: Any) -> dict[str, Any]:
    for st in defn["steps"]:
        if st["key"] == key:
            st.update(changes)
    return defn


@pytest.mark.parametrize(
    ("name", "mutate", "code"),
    [
        (
            "invented plugin",
            lambda d: _with_step(d, "rank", plugin="evil.exec@1.0.0"),
            "unknown_plugin_version",
        ),
        (
            "unknown version",
            lambda d: _with_step(d, "rank", plugin="analysis.rank@9.9.9"),
            "unknown_plugin_version",
        ),
        ("not a pin", lambda d: _with_step(d, "rank", plugin="analysis.rank"), "bad_plugin_ref"),
        ("cycle", lambda d: _with_step(d, "ingest", depends_on=["result"]), "cycle"),
        ("unknown key", lambda d: d | {"exec": "rm -rf /"}, "invalid_definition"),
        (
            "schema",
            lambda d: _with_step(
                d,
                "artifact",
                input_refs={"data": "step:stats.row_count"},
                depends_on=["rank", "stats"],
            ),
            "incompatible_schema",
        ),
        ("missing input", lambda d: _with_step(d, "rank", input_refs={}), "missing_input"),
        (
            "draft plugin",
            lambda d: _with_step(d, "rank", plugin="html.extract@1.0.0"),
            "plugin_not_active",
        ),
        ("python_only false", lambda d: d | {"python_only": False}, "python_only_required"),
        (
            "ai calls",
            lambda d: d | {"budget": d["budget"] | {"max_ai_calls": 5}},
            "ai_calls_not_allowed",
        ),
        ("no budget", lambda d: d | {"budget": {"max_ai_calls": 0}}, "budget_missing"),
        (
            "huge budget",
            lambda d: d | {"budget": d["budget"] | {"max_wall_seconds": 86_400}},
            "budget_exceeds_cap",
        ),
        ("bad config", lambda d: _with_step(d, "rank", config={"columnz": "x"}), "config_invalid"),
        ("parallel", lambda d: d | {"max_parallel": 16}, "max_parallel_exceeded"),
    ],
)
async def test_invalid_proposals_are_refused(bctx: BCtx, name: str, mutate: Any, code: str) -> None:
    rep = await _validate(bctx, mutate(_products()))
    assert not rep.ok and code in _codes(rep), (name, rep.problems)
    assert composer.proposal_status(rep) is ProposalStatus.invalid
    assert rep.plan_sha256 is None


async def test_unbounded_foreach_and_worker_plugins_are_refused(bctx: BCtx) -> None:
    defn = _products()
    defn["steps"].append(
        {
            "key": "each",
            "plugin": "analysis.stats.summary@1.0.0",
            "depends_on": ["rank"],
            "foreach": {"items": "step:rank.table.rows"},
            "inputs": {"table": {"$item": ""}},
        }
    )
    assert "unbounded_foreach" in _codes(await _validate(bctx, defn))
    # write side effect + network + worker mode: every reason is named
    defn = _with_step(
        _products(),
        "result",
        plugin="orch.freefall.task.submit@1.0.0",
        inputs={"session_id": "s", "instruction": "x"},
        input_refs={},
    )
    codes = _codes(await _validate(bctx, defn))
    assert {"side_effect_not_allowed", "network_not_allowed"} <= codes, codes
    assert codes & {"plugin_not_active", "plugin_not_eligible"}, codes  # draft here (worker mode)


async def test_python_only_false_with_ai_plugin(bctx: BCtx) -> None:
    """No built-in uses AI (ai_usage != none), so `python_only_ai_plugin` cannot be
    triggered with the real catalogue; builder proposals refuse python_only false anyway."""
    assert all(s.ai_usage == "none" for s in catalogue.current().specs())
    rep = await _validate(bctx, _products() | {"python_only": False})
    assert _codes(rep) == {"python_only_required"}


async def test_generated_draft_step_is_blocked_not_invalid(bctx: BCtx) -> None:
    defn = _products()
    defn["steps"].append(
        {
            "key": "sentiment",
            "plugin": "gen.text_sentiment@0.1.0",
            "inputs": {"text": "hello"},
        }
    )
    defn["steps"].append({"key": "missing_gen", "plugin": "gen.not_there@0.1.0"})
    rep = await _validate(bctx, defn)
    assert rep.blocked_steps == ["sentiment", "missing_gen"]
    assert _codes(rep) == {"capability_not_active"}
    assert composer.proposal_status(rep) is ProposalStatus.blocked
    assert rep.levels and rep.plan_sha256 is None and not rep.ok
    # the what-if still checks the draft's registered schema
    _with_step(defn, "sentiment", inputs={"text": 3})
    rep = await _validate(bctx, defn)
    assert "incompatible_schema" in _codes(rep)
    assert composer.proposal_status(rep) is ProposalStatus.invalid
    # outside the generated namespace a draft is simply not active
    rep = await _validate(bctx, defn, generated_namespace="other")
    assert "plugin_not_active" in _codes(rep) and rep.blocked_steps == []


async def test_validate_never_raises(bctx: BCtx) -> None:
    bad: Any
    for bad in (None, [], "x", {"schema_version": 1}, {"schema_version": 2, "steps": "x"}):
        rep = await _validate(bctx, bad)
        assert not rep.ok and rep.problems[0].code == "invalid_definition"


# --------------------------------------------------------------------------- Demo B

DATASET_1 = [
    ("Widget", "tools", 10.0, "USD"),
    ("Gadget", "tools", 20.0, "EUR"),
    ("Sprocket", "parts", 4.0, "GBP"),
    ("Bolt", "parts", 1.5, "USD"),
    ("Gizmo", "toys", 50.0, "EUR"),
]
DATASET_2 = [
    ("Lamp", "home", 30.0, "GBP"),
    ("Chair", "home", 80.0, "USD"),
    ("Kettle", "kitchen", 25.0, "EUR"),
    ("Pan", "kitchen", 40.0, "USD"),
    ("Mug", "kitchen", 8.0, "GBP"),
    ("Rug", "home", 120.0, "EUR"),
]


def _csv(rows: list[tuple[str, str, float, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "category", "price", "currency"])
    w.writerows(rows)
    return buf.getvalue()


def _expected(rows: list[tuple[str, str, float, str]]) -> dict[str, tuple[float, float, int]]:
    """name -> (price_usd, premium over category min, rank by price_usd), computed here."""
    usd = {n: round(p * demos.RATES[c], 2) for n, _, p, c in rows}
    cat_min: dict[str, float] = {}
    for n, cat, _, _ in rows:
        cat_min[cat] = min(cat_min.get(cat, usd[n]), usd[n])
    ordered = sorted(usd.values())
    return {
        n: (usd[n], round(usd[n] - cat_min[cat], 2), ordered.index(usd[n]) + 1)
        for n, cat, _, _ in rows
    }


async def _run(ctx: BCtx, version: int, csv_text: str) -> Any:
    from app.orchestrator.scopes import scopes_for_role

    async with ctx.maker() as db:
        started = await workflows.start_run(
            db,
            "builder.demo_b",
            version,
            owner_user_id=ctx.user_id,
            scopes=scopes_for_role("user"),
            settings=ctx.settings,
            idempotency_key=f"b-{uuid.uuid4().hex[:12]}",
            inputs={"data_csv": csv_text, "rates": demos.RATES},
        )
        await db.commit()
    return await drain(ctx, started.task.id)  # type: ignore[arg-type]


async def _step_output(ctx: BCtx, task_id: uuid.UUID, key: str) -> dict[str, Any]:
    async with ctx.maker() as db:
        step = await db.scalar(
            select(OrchStep).where(OrchStep.task_id == task_id, OrchStep.step_key == key)
        )
        assert step is not None, key
        assert step.output is not None, (key, step.status)
        row = await db.get(PluginExecution, uuid.UUID(step.output["execution_id"]))
        assert row is not None and row.output is not None
        return dict(row.output)


async def test_demo_b_compose_publish_and_run_twice(bctx: BCtx) -> None:
    async with bctx.maker() as db:
        facts = await composer.load_plugin_facts(db)
    assert "gen.text_sentiment@0.1.0" not in facts  # drafts are not offered
    requirement = (
        "Ingest an Excel or CSV of products, normalise prices, compare, rank, chart and report"
    )
    with forbid_model_calls() as guard:
        defn = composer.compose(
            resolution(DEMO_B_TAGS),
            params=DEMO_B_PARAMS,
            plugins=facts,
            title="Product price comparison",
            description=requirement,
        )
        assert defn is not None
        rep = await _validate(bctx, defn)
        assert rep.ok, rep.problems
        assert rep.python_only and rep.side_effects["chart_artifact"] == "artifact"
        published = dict(defn, id="builder.demo_b")
        async with bctx.maker() as db:
            row, created = await workflows.create_version(
                db, workflows.parse_definition(published), actor="test", settings=bctx.settings
            )
            await db.commit()
        assert created and row.version == 1
        for data in (DATASET_1, DATASET_2):
            task = await _run(bctx, 1, _csv(data))
            assert task.status == "succeeded", task.status
            ranked = (await _step_output(bctx, task.id, "rank"))["table"]["rows"]
            want = _expected(data)
            assert len(ranked) == len(data)
            for r in ranked:
                usd, premium, rank = want[r["name"]]
                assert r["price_usd"] == pytest.approx(usd)
                assert r["price_usd_premium"] == pytest.approx(premium)
                assert r["price_usd_rank"] == rank
            chart = await _step_output(bctx, task.id, "chart")
            assert chart["kind"] == "bar" and chart["point_count"] == len(data)
            report = await _step_output(bctx, task.id, "report")
            assert report["result"]["title"] == "Product price comparison"
            async with bctx.maker() as db:
                steps = list(await db.scalars(select(OrchStep).where(OrchStep.task_id == task.id)))
            status = {s.step_key: s.status for s in steps}
            assert status["ingest_xlsx"] == "skipped" and status["ingest_csv"] == "succeeded"
    assert guard.count == 0
    async with bctx.maker() as db:
        assert await db.scalar(select(func.count()).select_from(Usage)) == 0


async def test_demo_b_runs_from_xlsx(bctx: BCtx) -> None:
    import base64

    from openpyxl import Workbook

    from app.orchestrator.scopes import scopes_for_role

    async with bctx.maker() as db:
        facts = await composer.load_plugin_facts(db)
    defn = composer.compose(resolution(DEMO_B_TAGS), params=DEMO_B_PARAMS, plugins=facts)
    assert defn is not None
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["name", "category", "price", "currency"])
    for r in DATASET_2:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    with forbid_model_calls() as guard:
        async with bctx.maker() as db:
            await workflows.create_version(
                db,
                workflows.parse_definition(dict(defn, id="builder.demo_b")),
                actor="test",
                settings=bctx.settings,
            )
            started = await workflows.start_run(
                db,
                "builder.demo_b",
                1,
                owner_user_id=bctx.user_id,
                scopes=scopes_for_role("user"),
                settings=bctx.settings,
                idempotency_key="xlsx-1",
                inputs={
                    "source_format": "xlsx",
                    "data_xlsx_base64": base64.b64encode(buf.getvalue()).decode(),
                    "rates": demos.RATES,
                },
            )
            await db.commit()
        task = await drain(bctx, started.task.id)  # type: ignore[arg-type]
    assert task.status == "succeeded" and guard.count == 0
    ranked = (await _step_output(bctx, task.id, "rank"))["table"]["rows"]
    want = _expected(DATASET_2)
    assert {r["name"]: r["price_usd_rank"] for r in ranked} == {k: v[2] for k, v in want.items()}


# --------------------------------------------------------------------------- designer


def _ai_resolution() -> Any:
    return resolution(DEMO_B_TAGS, outcome=Outcome.needs_ai_design)


async def _design(ctx: BCtx, ai: FakeBuilderAi, *, ai_mode: AiMode = AiMode.allowed) -> Any:
    async with ctx.maker() as db:
        facts = await composer.load_plugin_facts(db)
        return await designer.design(
            db,
            ai,
            user_id=ctx.user_id,
            ai_mode=ai_mode,
            requirement_id=None,
            correlation_id=uuid.uuid4(),
            resolution=_ai_resolution(),
            plugins=facts,
            settings=ctx.settings,
            builder=BS,
            requirement_text="Compare product prices",
            params=DEMO_B_PARAMS,
        )


async def test_designer_uses_compiler_feedback(bctx: BCtx) -> None:
    good = _products()
    bad = _with_step(_products(), "rank", plugin="evil.exec@1.0.0")
    ai = FakeBuilderAi([{"definition": bad, "notes": "first"}, {"definition": good}])
    with forbid_model_calls():
        result = await _design(bctx, ai)
    assert result.ok and result.attempts == 2 and len(result.call_ids) == 2
    assert result.definition == good and result.refused is None
    assert len(ai.calls) == 2
    first, second = ai.calls
    assert first["purpose"] == "workflow_generation" and first["reason"] == "novel_composition"
    assert first["model_cls"] is designer.DesignAnswer and first["attempt"] == 1
    assert "unknown_plugin_version" not in first["prompt"]
    assert "unknown_plugin_version" in second["prompt"] and second["attempt"] == 2
    assert second["system"] == first["system"]


async def test_designer_invalid_output_counts_and_feeds_back(bctx: BCtx) -> None:
    ai = FakeBuilderAi(
        [
            {"definition": _products(), "notes": "x" * 2000},  # notes too long: invalid output
            {"definition": _products(), "unexpected": 1},  # unknown key: invalid output
            {"definition": _products() | {"python_only": False}},
        ]
    )
    result = await _design(bctx, ai)
    assert result.attempts == 3 and not result.ok and len(result.call_ids) == 3
    assert "invalid_output" in ai.calls[1]["prompt"]
    assert _codes(result.report) == {"python_only_required"}


async def test_designer_refusals_make_no_call(bctx: BCtx) -> None:
    ai = FakeBuilderAi([{"definition": _products()}], blocked=AiBlock.budget_exhausted)
    result = await _design(bctx, ai)
    assert result.refused == "budget_exhausted" and ai.calls == [] and result.attempts == 0
    ai = FakeBuilderAi([{"definition": _products()}])
    result = await _design(bctx, ai, ai_mode=AiMode.off)
    assert result.refused == "request_ai_off" and ai.calls == []
    # a gateway refusal mid-loop stops it
    ai = FakeBuilderAi([BuilderAiRefused("rate_limited", call_id=7)])
    result = await _design(bctx, ai)
    assert result.refused == "rate_limited" and len(ai.calls) == 1 and result.call_ids == [7]


async def test_designer_reuses_an_identical_previous_design(bctx: BCtx) -> None:
    ai = FakeBuilderAi([{"definition": _products()}])
    first = await _design(bctx, ai)
    assert first.ok
    async with bctx.maker() as db, db.begin():
        req = BuilderRequirement(
            owner_user_id=bctx.user_id,
            idempotency_key="k1",
            request_digest="0" * 64,
            text="Compare product prices",
            ai_mode="allowed",
            requirement_key="0" * 64,
            outcome="needs_ai_design",
            resolution={},
        )
        db.add(req)
        await db.flush()
        db.add(
            BuilderWorkflowProposal(
                requirement_id=req.id,
                owner_user_id=bctx.user_id,
                revision=1,
                origin="ai",
                definition=first.definition,
                definition_sha256=first.report.definition_sha256,
                compile=first.report.model_dump(mode="json"),
                context_sha256=first.context_sha256,
                status="valid",
            )
        )
    ai2 = FakeBuilderAi([])
    with forbid_model_calls():
        again = await _design(bctx, ai2, ai_mode=AiMode.off)
    assert again.ok and again.attempts == 0 and ai2.calls == []
    assert again.reused_proposal_id is not None and again.context_sha256 == first.context_sha256
    # another owner never sees it
    async with bctx.maker() as db:
        assert (
            await designer.find_previous_design(
                db, owner_user_id=uuid.uuid4(), context_sha256=first.context_sha256
            )
            is None
        )
