"""Workstream A on a real database: the installed built-in catalogue (registry rows), the demo
workflows published with workflows.create_version, and builder.requirement_mappings.

Every resolution runs inside `forbid_model_calls()` and must make zero model attempts and write
zero ai.usage rows: the resolver is deterministic and never reaches a model path."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.attribution import forbid_model_calls
from app.builder import resolver
from app.builder.contracts import AiBlock, AiMode, AiReason, Outcome, Resolution
from app.builder.settings import BuilderSettings
from app.core.config import Settings
from app.models.ai import Usage
from app.models.builder import BuilderRequirementMapping
from app.plugins import catalogue, demos, workflows
from tests.graph_kit import tuned

pytestmark = pytest.mark.db

FIX = Path(__file__).parent / "fixtures" / "plugins"
PRODUCTS_CSV = (FIX / "products.csv").read_text()
CANDLES_CSV = (FIX / "candles.csv").read_text()
BSET = BuilderSettings(_env_file=None)  # type: ignore[call-arg]

DEMO_A = "Compare product prices from the products CSV, convert them to EUR and rank them"
DEMO_G = (
    "Compare product prices in shop_a.csv, convert to EUR and show the top 5",
    "Compare product prices in shop-b.csv, convert to GBP and show the top 10",
    "Compare product prices in winter-sale.v2.csv, convert to USD and show the top 3",
    "compare PRODUCT prices in q3_2026.csv; convert to INR and show the top 25!",
    "Compare product prices in x.csv, convert to JPY and show the top 1",
)
DEMO_B = "ingest an Excel or CSV of products, normalise prices, compare, rank, chart and report"
DEMO_D = "analyse the sentiment of these reviews"
DEMO_E = (
    "Research the BTC hourly candles: compute RSI, EMA and ATR indicators, detect market "
    "structure and signals, then evaluate entry and exit points for each setup"
)
TRADE = "Compute RSI on the candles and place a buy order when it drops below 30"


@pytest.fixture
async def maker(db_clean: str, settings: Settings) -> AsyncIterator[async_sessionmaker]:
    from app.plugins import registry

    engine = create_async_engine(db_clean, pool_size=5)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    catalogue.install(None)  # the real built-in catalogue
    s = tuned(settings)
    async with sm() as db:
        await registry.sync_catalogue(db, catalogue.current().specs(), actor="test")
        await db.commit()
    async with sm() as db:
        for wid in demos.DEFINITIONS_V2:
            await workflows.create_version(db, demos.definition_v2(wid), actor="test", settings=s)
        for wid in demos.DEFINITIONS:
            await workflows.create_version(db, demos.definition(wid), actor="test", settings=s)
        await db.commit()
    try:
        yield sm
    finally:
        catalogue.install(None)
        await engine.dispose()


async def _resolve(
    sm: async_sessionmaker[AsyncSession],
    text: str,
    params: dict[str, Any] | None = None,
    *,
    ai_mode: AiMode = AiMode.allowed,
    ai_block: AiBlock | None = None,
    user_id: uuid.UUID | None = None,
) -> Resolution:
    with forbid_model_calls() as guard:
        async with sm() as db:
            res = await resolver.resolve(
                db,
                text=text,
                params=params or {},
                ai_mode=ai_mode,
                user_id=user_id,
                ai_block=ai_block,
                settings=BSET,
            )
            usage = await db.scalar(select(func.count()).select_from(Usage))
    guard.assert_none()
    assert guard.attempts == []
    assert usage == 0
    return res


def _need(res: Resolution, tag: str):
    return next(n for n in res.needs if n.capability == tag)


async def test_demo_a_reuses_the_published_product_comparison(maker) -> None:
    res = await _resolve(maker, DEMO_A, {"products_csv": PRODUCTS_CSV}, ai_mode=AiMode.off)
    assert res.outcome == Outcome.reuse_workflow
    top = res.workflows[0]
    assert (top.workflow_id, top.version, top.via) == ("demo.products_parallel", 1, "pattern")
    assert top.pattern_id == "product_comparison"
    assert top.run_inputs == {"products_csv": PRODUCTS_CSV}
    assert top.missing_inputs == []
    assert top.python_only is True
    assert all(p.endswith("@1.0.0") for p in top.plugins)
    assert [w.workflow_id for w in res.workflows if w.via == "pattern"] == [
        "demo.products_parallel",
        "demo.products_compare",
    ]
    v1 = res.workflows[1]
    assert v1.run_inputs == {"parse": {"text": PRODUCTS_CSV}}
    assert res.ai.needed is False
    assert res.ai.reasons == []
    assert res.ai.allowed is False
    assert res.ai.blocked_by is None
    assert res.ai.explanation == (
        "Existing approved workflow demo.products_parallel v1 covers this; no AI needed."
    )
    assert res.gaps == []
    assert {n.status for n in res.needs} == {"available"}
    assert any("Vocabulary matched" in e and "'compare'" in e for e in res.explanation)
    assert res.requirement_key == resolver.requirement_key(DEMO_A, {"products_csv": "x"})


async def test_demo_a_without_content_needs_parameters(maker) -> None:
    res = await _resolve(maker, DEMO_A)
    assert res.outcome == Outcome.needs_parameters
    assert res.workflows[0].missing_inputs == ["products_csv"]
    assert [p.name for p in res.missing_params] == ["products_csv"]
    assert res.ai.needed is False


async def test_demo_g_variations_share_key_and_workflow(maker) -> None:
    results = []
    for i, text in enumerate(DEMO_G):
        csv = PRODUCTS_CSV if i % 2 == 0 else PRODUCTS_CSV.replace("\n", "\r\n")
        results.append(await _resolve(maker, text, {"products_csv": csv}))
    assert len({r.requirement_key for r in results}) == 1
    assert {(r.workflows[0].workflow_id, r.workflows[0].version) for r in results} == {
        ("demo.products_parallel", 1)
    }
    for r, text in zip(results, DEMO_G, strict=True):
        assert r.outcome == Outcome.reuse_workflow
        assert r.ai.needed is False
        values = {p.name: p for p in r.params}
        assert values["target_currency"].source == "text"
        span = values["top_n"].span
        assert span is not None and text[span[0] : span[1]] == str(values["top_n"].value)
    files = [p.value for r in results for p in r.params if p.name == "file"]
    assert sorted(files) == sorted(
        ["shop_a.csv", "shop-b.csv", "winter-sale.v2.csv", "q3_2026.csv", "x.csv"]
    )


async def test_demo_b_composes_from_active_plugins(maker) -> None:
    res = await _resolve(maker, DEMO_B, ai_mode=AiMode.off)
    assert res.outcome == Outcome.compose
    assert res.ai.needed is False
    assert res.ai.blocked_by is None
    assert [w for w in res.workflows if w.via != "catalogue"] == []
    tags = [n.capability for n in res.needs]
    assert tags == [
        "table.parse.excel",
        "table.parse.csv",
        "table.normalize.currency",
        "analysis.compare.numeric",
        "analysis.rank",
        "report.chart.data",
        "report.artifact.draft",
    ]
    for n in res.needs:
        assert n.status == "available"
        assert n.plugins and all(p.lifecycle in ("active", "deprecated") for p in n.plugins)
        assert all(p.execution_mode == "inproc" and p.ai_usage == "none" for p in n.plugins)
    assert _need(res, "report.artifact.draft").plugins[0].side_effect == "artifact"
    assert {p.ref for p in _need(res, "analysis.rank").plugins} == {
        "analysis.rank@1.0.0",
        "analysis.score.weighted@1.0.0",
    }
    assert any("does not cover: table.parse.excel, report.chart.data" in e for e in res.explanation)


async def test_demo_d_unsupported_with_ai_off(maker) -> None:
    res = await _resolve(maker, DEMO_D, ai_mode=AiMode.off)
    assert res.outcome == Outcome.capability_gap
    assert [g.key for g in res.gaps] == ["text_sentiment"]
    gap = res.gaps[0]
    assert gap.capability == "text.classify.sentiment"
    assert gap.generation_allowed is True
    assert gap.terms == ["sentiment"]
    assert res.ai.needed is True
    assert res.ai.reasons == [AiReason.missing_capability]
    assert res.ai.allowed is False
    assert res.ai.blocked_by == AiBlock.request_ai_off
    allowed = await _resolve(maker, DEMO_D, ai_mode=AiMode.allowed)
    assert allowed.ai.allowed is True and allowed.ai.blocked_by is None
    budget = await _resolve(maker, DEMO_D, ai_block=AiBlock.budget_exhausted)
    assert (budget.ai.allowed, budget.ai.blocked_by) == (False, AiBlock.budget_exhausted)


async def test_demo_e_trading_research_with_entry_exit_gap(maker) -> None:
    res = await _resolve(maker, DEMO_E, {"candles_csv": CANDLES_CSV})
    assert res.outcome == Outcome.capability_gap
    assert [g.key for g in res.gaps] == ["research_setup_evaluate"]
    assert res.gaps[0].generation_allowed is True
    assert {n.capability for n in res.needs} >= {
        "research.indicator.rsi",
        "research.indicator.ema",
        "research.indicator.atr",
        "research.structure",
        "research.strategy.signals",
    }
    assert {n.status for n in res.needs} == {"available"}
    # no fabrication: no plugin is claimed for the missing capability
    assert all(
        "research.setup.evaluate" not in p.capabilities for n in res.needs for p in n.plugins
    )
    top = res.workflows[0]
    assert (top.workflow_id, top.via, top.missing_inputs) == (
        "demo.trading_research",
        "pattern",
        [],
    )
    assert res.ai.reasons == [AiReason.missing_capability]


async def test_trade_execution_is_refused_not_generated(maker) -> None:
    res = await _resolve(maker, TRADE)
    assert res.outcome == Outcome.capability_gap
    gap = next(g for g in res.gaps if g.key == "trade_execution")
    assert gap.generation_allowed is False
    assert gap.refusal and "No trade execution" in gap.refusal
    assert res.ai.needed is False  # nothing generatable: AI cannot help
    assert res.ai.reasons == []
    assert _need(res, "research.indicator.rsi").status == "available"
    for text, key in (
        ("backtest the rsi strategy on candles", "research_backtest"),
        ("connect to my broker and research candles", "broker_connection"),
    ):
        r = await _resolve(maker, text)
        assert [g.key for g in r.gaps if not g.generation_allowed] == [key]


async def _owned_proposal(db: AsyncSession, key: str) -> tuple[uuid.UUID, uuid.UUID]:
    """(user id, proposal id): a user, a requirement and a proposal of theirs."""
    uid, rid, pid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await db.execute(sql(
        "INSERT INTO core.users (id, email, password_hash, role_id) VALUES "
        "(:u, :e, 'x', (SELECT min(id) FROM core.roles))"
    ), {"u": uid, "e": f"{uid.hex[:12]}@example.invalid"})  # fmt: skip
    await db.execute(sql(
        "INSERT INTO builder.requirements (id, owner_user_id, idempotency_key, request_digest, "
        "text, ai_mode, requirement_key, outcome, resolution, correlation_id) VALUES (:r, :u, "
        "'k', repeat('d', 64), 'x', 'off', :k, 'compose', '{}', gen_random_uuid())"
    ), {"r": rid, "u": uid, "k": key})  # fmt: skip
    await db.execute(sql(
        "INSERT INTO builder.workflow_proposals (id, requirement_id, owner_user_id, revision, "
        "origin, definition, definition_sha256, compile, status) VALUES (:p, :r, :u, 1, "
        "'compose', '{}', repeat('a', 64), '{}', 'published')"
    ), {"p": pid, "r": rid, "u": uid})  # fmt: skip
    return uid, pid


async def test_mapping_beats_patterns(maker) -> None:
    key = resolver.requirement_key(DEMO_A, {"products_csv": PRODUCTS_CSV})
    async with maker() as db, db.begin():
        owner, pid = await _owned_proposal(db, key)
        other, _ = await _owned_proposal(db, "0" * 64)
        db.add(
            BuilderRequirementMapping(
                requirement_key=key, workflow_id="demo.products_compare", workflow_version=1,
                source_proposal_id=pid,
            )
        )  # fmt: skip
    # A mapping is its owner's: another user (or no user) resolves by pattern as before.
    for who in (other, None):
        r = await _resolve(maker, DEMO_A, {"products_csv": "x"}, user_id=who)
        assert all(w.via != "mapping" for w in r.workflows), who
    res = await _resolve(maker, DEMO_A, {"products_csv": "other content, same key"},
                         user_id=owner)  # fmt: skip
    assert res.requirement_key == key
    top = res.workflows[0]
    assert (top.workflow_id, top.version, top.via, top.score) == (
        "demo.products_compare",
        1,
        "mapping",
        1.0,
    )
    assert top.run_inputs == {"parse": {"text": "other content, same key"}}
    assert res.outcome == Outcome.reuse_workflow
    assert res.ambiguities == []
    assert any("Requirement mapping hit" in e for e in res.explanation)
    # the pattern workflow is still listed, below the mapping
    assert [w.workflow_id for w in res.workflows[:2]] == [
        "demo.products_compare",
        "demo.products_parallel",
    ]


async def test_draft_capability_is_not_regenerated(maker) -> None:
    res = await _resolve(maker, "fetch a url and extract links from the web page")
    gap = next(g for g in res.gaps if g.capability == "net.fetch")
    assert gap.generation_allowed is False
    assert gap.refusal and "net.fetch@1.0.0 (draft)" in gap.refusal
    assert _need(res, "net.fetch").status == "blocked"
    assert _need(res, "text.extract.urls").status == "available"


async def test_parameter_conflict_is_ambiguous(maker) -> None:
    res = await _resolve(
        maker,
        "compare product prices under $500 and a budget of 700",
        {"products_csv": PRODUCTS_CSV},
        ai_mode=AiMode.off,
    )
    assert res.outcome == Outcome.ambiguous
    assert res.ambiguities[0].kind == "parameter"
    assert res.ambiguities[0].options == ["500", "700"]
    assert res.ai.reasons == [AiReason.ambiguous_requirement]
    assert res.ai.blocked_by == AiBlock.request_ai_off


async def test_novel_and_unknown_requirements(maker) -> None:
    novel = await _resolve(maker, "plan a trip route and compute the rsi of the candles")
    assert novel.outcome == Outcome.needs_ai_design
    assert novel.ai.reasons == [AiReason.novel_composition]
    unknown = await _resolve(maker, "write a poem about the sea", ai_mode=AiMode.off)
    assert unknown.outcome == Outcome.needs_ai_design
    assert unknown.ai.reasons == [AiReason.no_known_pattern]
    assert unknown.ai.blocked_by == AiBlock.request_ai_off
    assert unknown.unmatched_terms == ["write", "poem", "sea"]


async def test_catalogue_suggestions_never_decide(maker) -> None:
    res = await _resolve(maker, "an issues summary when validation removed rows")
    cat = [w for w in res.workflows if w.via == "catalogue"]
    assert [w.workflow_id for w in cat][:1] == ["demo.flights_conditional"]
    assert 0 < cat[0].score <= 0.5
    assert res.outcome == Outcome.compose
