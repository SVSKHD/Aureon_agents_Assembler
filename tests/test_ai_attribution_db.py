"""AI invocation attribution against the real ai.usage table (migration 0043): the columns the
stores write fit the schema and its CHECK constraints, ai_usage_for() counts what is attributed
to an execution / run / correlation, and a Claude PR review writes its CLI row end to end."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.attribution import ai_usage_for
from app.ai.budget import PgUsageStore, Settlement
from app.ai.gateway import ClaudeGateway
from app.core.config import Settings
from app.integrations.claude_cli import CLI_DEFAULT_MODEL, ClaudeCLI, CLIResult
from app.models.ai import Usage
from app.plugins.context import AiNecessity, AiPurpose, TraceContext, ai_purpose, bind
from tests.fake_claude import FakeClaude, text_reply
from tests.test_ai_attribution_unit import ENVELOPE, KEY
from tests.test_ai_providers import GEMINI_STREAM, Script, _gemini, _stream
from tests.test_ai_providers import _s as _prov_settings
from tests.test_claude_review_db import ReviewEnv, env, mock_pr, run_review  # noqa: F401
from tests.test_claude_review_unit import GOOD, envelope
from tests.test_github_db import API, gh_env  # noqa: F401

pytestmark = pytest.mark.db


@pytest.fixture
async def maker(db_clean: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db_clean)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _rows(maker: async_sessionmaker[AsyncSession]) -> list[Usage]:
    async with maker() as db:
        return list((await db.scalars(select(Usage).order_by(Usage.id))).all())


def _gw(settings: Settings, maker: Any, *replies: Any) -> ClaudeGateway:
    s = settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
    return ClaudeGateway(s, PgUsageStore(maker), client=FakeClaude(list(replies)))


async def _call(gw: ClaudeGateway, **kw: Any) -> Any:
    return await gw.call(
        agent="general",
        budget="chat",
        system="test",
        messages=[{"role": "user", "content": "hi"}],
        **kw,
    )


async def test_gateway_row_carries_trace_purpose_and_response_model(
    settings: Settings, maker: async_sessionmaker[AsyncSession]
) -> None:
    gw = _gw(settings, maker, text_reply("ok", model="claude-opus-5-5-20261101"))
    t = TraceContext(
        correlation_id=uuid.uuid4(),
        workflow_id="wf.demo",
        workflow_version=2,
        run_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        retry_count=1,
    )
    with bind(t), ai_purpose(AiPurpose.unstructured_interpretation, AiNecessity.replaceable):
        await _call(gw, model="claude-opus-5-5")
    (row,) = await _rows(maker)
    assert row.outcome == "ok" and row.provider == "anthropic"
    assert row.model == "claude-opus-5-5" and row.response_model == "claude-opus-5-5-20261101"
    assert row.tokens_known and row.cost_known and row.cost_usd > 0
    assert (row.correlation_id, row.workflow_id, row.workflow_version) == (
        t.correlation_id,
        "wf.demo",
        2,
    )
    assert (row.run_id, row.step_id, row.execution_id, row.retry_count) == (
        t.run_id,
        t.step_id,
        t.execution_id,
        1,
    )
    assert (row.purpose, row.necessity, row.category) == (
        "unstructured_interpretation",
        "replaceable",
        "workflow",
    )


async def test_unattributed_and_failed_calls(
    settings: Settings, maker: async_sessionmaker[AsyncSession]
) -> None:
    gw = _gw(settings, maker, text_reply("ok"), RuntimeError("boom"))
    await _call(gw)
    with pytest.raises(Exception, match="Claude call failed"):
        await _call(gw)
    ok, failed = await _rows(maker)
    assert (ok.purpose, ok.necessity, ok.category) == ("unspecified", "required", "other")
    assert ok.correlation_id is None and ok.run_id is None and ok.tokens_known
    assert failed.outcome == "error" and failed.tokens_known is False
    assert failed.cost_known is False and failed.response_model is None


async def test_gemini_row_fits_the_provider_constraint(
    settings: Settings, maker: async_sessionmaker[AsyncSession]
) -> None:
    script = Script(httpx.Response(200, content=GEMINI_STREAM))
    await _stream(_gemini(_prov_settings(settings), script, PgUsageStore(maker)))  # type: ignore[arg-type]
    (row,) = await _rows(maker)
    assert row.provider == "gemini" and row.outcome == "ok" and row.tokens_known


async def test_cli_row_is_recorded_but_not_budgeted(
    settings: Settings, maker: async_sessionmaker[AsyncSession]
) -> None:
    async def runner(*_a: Any) -> CLIResult:
        return CLIResult(0, json.dumps(ENVELOPE), "", 900, False)

    store = PgUsageStore(maker)
    cli = ClaudeCLI(settings, runner=runner, store=store)
    await cli.run("p", "/bin/claude")
    (row,) = await _rows(maker)
    assert (row.provider, row.budget, row.agent, row.model) == (
        "claude_cli",
        "reserve",
        "claude_review",
        CLI_DEFAULT_MODEL,
    )
    assert row.outcome == "ok" and row.response_model == "claude-sonnet-5-5"
    assert row.output_tokens == 305 and row.cost_usd == Decimal("0.042100")
    assert row.tokens_known and row.cost_known and row.latency_ms == 900
    spend = await store.spend()  # notional subscription cost: recorded, never budgeted
    assert spend.by_budget.get("reserve", Decimal(0)) == 0 and spend.total == 0


async def test_ai_usage_for_counts_per_execution_run_and_correlation(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    store = PgUsageStore(maker)
    run, corr = uuid.uuid4(), uuid.uuid4()
    ex_a, ex_b = uuid.uuid4(), uuid.uuid4()

    async def record(ex: uuid.UUID, s: Settlement, purpose: AiPurpose) -> None:
        t = TraceContext(correlation_id=corr, run_id=run, execution_id=ex)
        with bind(t), ai_purpose(purpose):
            await store.record(
                agent="t", budget="reserve", model="m", provider="anthropic", settlement=s
            )

    ok = Settlement(
        outcome="ok",
        input_tokens=100,
        output_tokens=10,
        cache_read_tokens=5,
        cache_write_tokens=1,
        cost_usd=Decimal("0.01"),
    )
    unknown = Settlement(
        outcome="error", cost_usd=Decimal("0.5"), tokens_known=False, cost_known=False
    )
    await record(ex_a, ok, AiPurpose.error_diagnosis)
    await record(ex_a, unknown, AiPurpose.error_diagnosis)
    await record(ex_b, ok, AiPurpose.research_review)
    async with maker() as db:
        a = await ai_usage_for(db, execution_id=ex_a)
        b = await ai_usage_for(db, execution_id=ex_b)
        by_run = await ai_usage_for(db, run_id=run)
        by_corr = await ai_usage_for(db, correlation_id=corr)
        none = await ai_usage_for(db, execution_id=uuid.uuid4())
        with pytest.raises(ValueError):
            await ai_usage_for(db)
    assert (a.calls, a.input_tokens, a.output_tokens, a.cache_read_tokens) == (2, 100, 10, 5)
    assert a.cost_usd == Decimal("0.01") and a.unknown_count == 1
    assert a.unknown_cost_usd == Decimal("0.5") and a.by_purpose == {"error_diagnosis": 2}
    assert a.by_provider == {"anthropic": 2} and not a.python_only
    assert b.calls == 1 and b.by_purpose == {"research_review": 1}
    assert by_run.calls == by_corr.calls == 3 and by_run.cost_usd == Decimal("0.02")
    assert none.calls == 0 and none.python_only and none.cost_usd == 0
    assert a.as_dict()["cost_usd"] == "0.010000"


async def test_claude_review_writes_a_code_review_cli_row(env: ReviewEnv) -> None:  # noqa: F811
    out = envelope(GOOD, total_cost_usd=0.0123, usage={"input_tokens": 700, "output_tokens": 70})
    async with env(out) as (e, _log):
        with respx.mock(base_url=API, assert_all_called=False) as router:
            mock_pr(router)
            await run_review(e)
        rows = await _rows(e.maker)
    (row,) = rows
    assert (row.provider, row.purpose, row.necessity, row.category) == (
        "claude_cli",
        "code_review",
        "user_requested",
        "devops",
    )
    assert row.outcome == "ok" and row.input_tokens == 700 and row.output_tokens == 70
    assert row.cost_usd == Decimal("0.012300") and row.tokens_known and row.cost_known
