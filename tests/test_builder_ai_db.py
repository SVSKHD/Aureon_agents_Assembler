"""The builder's AI interface against the test database: every attempt and refusal writes a
builder.ai_calls row in the caller's transaction, usage_id links it to the gateway's ai.usage
row (agent and budget `builder`, the declared purpose, the requirement's correlation id), the
budget cap and the daily limit refuse before any client call, and the requirement's usage
summary matches ai.usage exactly (unknown cost stays NULL). Claude is a scripted fake."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.attribution import ai_usage_for, forbid_model_calls
from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway, RateLimited
from app.builder.ai import BuilderAi, execution_usage, usage_for_requirement
from app.builder.ai_types import BuilderAiInvalidOutput, BuilderAiRefused
from app.builder.contracts import AiMode
from app.builder.settings import BuilderSettings, set_builder_settings
from app.core.config import Settings
from app.models.ai import Usage
from app.models.auth import User
from app.models.builder import BuilderAiCall, BuilderRequirement
from tests.fake_claude import FakeClaude, text_reply

pytestmark = pytest.mark.db
KEY = "sk-ant-api03-" + "d" * 40
GOOD = '{"name": "daily", "steps": ["a"]}'


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    steps: list[str]


def _bs(**over: Any) -> BuilderSettings:
    base: dict[str, Any] = {
        "BUILDER_ENABLED": True,
        "BUILDER_AI_ENABLED": True,
        "BUILDER_AI_BUDGET_USD": Decimal("5"),
        "BUILDER_AI_CALLS_PER_DAY": 20,
    }
    return BuilderSettings(_env_file=None, **{**base, **over})  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    yield
    set_builder_settings(None)


@dataclass
class Rig:
    maker: async_sessionmaker[AsyncSession]
    user_id: uuid.UUID
    req_id: uuid.UUID
    cid: uuid.UUID
    core: Settings

    def ai(self, replies: list[Any], **over: Any) -> tuple[BuilderAi, FakeClaude]:
        b = _bs(**over)
        set_builder_settings(b)  # budget.py reads the builder cap from the process settings
        fake = FakeClaude(replies)
        gw = ClaudeGateway(self.core, PgUsageStore(self.maker), client=fake)
        return BuilderAi(gw, settings=b, core_settings=self.core), fake

    async def call(self, ai: BuilderAi, db: AsyncSession, **kw: Any) -> Any:
        args: dict[str, Any] = {
            "user_id": self.user_id,
            "ai_mode": AiMode.allowed,
            "purpose": "workflow_generation",
            "reason": "no catalogue workflow matches",
            "model_cls": Out,
            "system": "Design a workflow as ONE JSON object.",
            "prompt": "summarise my day",
            "requirement_id": self.req_id,
        }
        return await ai.call_json(db, **{**args, **kw})


@pytest.fixture
async def rig(db_clean: str, settings: Settings) -> AsyncIterator[Rig]:
    engine = create_async_engine(db_clean)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        u = User(email="builder-ai@spasta.online", password_hash="x", role_id=2)
        db.add(u)
        await db.flush()
        req = BuilderRequirement(
            owner_user_id=u.id,
            idempotency_key="k1",
            request_digest="0" * 64,
            text="summarise my day",
            params={},
            ai_mode="allowed",
            requirement_key=hashlib.sha256(b"r").hexdigest(),
            outcome="needs_ai_design",
            resolution={},
        )
        db.add(req)
        await db.flush()
        ids = (u.id, req.id, req.correlation_id)
    core = settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
    try:
        yield Rig(maker, ids[0], ids[1], ids[2], core)
    finally:
        await engine.dispose()


async def _rows(rig: Rig) -> list[BuilderAiCall]:
    async with rig.maker() as db:
        q = select(BuilderAiCall).order_by(BuilderAiCall.id)
        return list((await db.execute(q)).scalars())


async def _usage(rig: Rig) -> dict[int, Usage]:
    async with rig.maker() as db:
        return {u.id: u for u in (await db.execute(select(Usage))).scalars()}


async def test_every_attempt_writes_a_linked_row(rig: Rig) -> None:
    ai, fake = rig.ai([
        text_reply(GOOD, input_tokens=300, output_tokens=40),
        text_reply('{"name": 1}'),
        RateLimited("slow down"),
        text_reply("no", stop_reason="refusal"),
    ])  # fmt: skip
    async with rig.maker() as db, db.begin():
        ok = await rig.call(ai, db)  # correlation id read from the requirement row
        with pytest.raises(BuilderAiInvalidOutput) as bad:
            await rig.call(ai, db, purpose="capability_generation", attempt=2)
        with pytest.raises(BuilderAiRefused) as err:
            await rig.call(ai, db, attempt=3)
        with pytest.raises(BuilderAiRefused) as refused:
            await rig.call(ai, db, attempt=4)
    assert err.value.code == "rate_limited" and refused.value.code == "refused"
    assert len(fake.calls) == 4

    rows = await _rows(rig)
    usage = await _usage(rig)
    assert [r.result for r in rows] == ["ok", "invalid_output", "error", "refused"]
    assert [r.id for r in rows] == [ok.call_id, bad.value.call_id, err.value.call_id,
                                    refused.value.call_id]  # fmt: skip
    assert len(usage) == 4 and {r.usage_id for r in rows} == set(usage)
    for r in rows:
        u = usage[r.usage_id]  # type: ignore[index]
        assert (u.agent, u.budget, u.provider) == ("builder", "builder", "anthropic")
        assert u.purpose == r.purpose and u.correlation_id == rig.cid == r.correlation_id
        assert (u.necessity, u.category) == ("user_requested", "workflow")
        assert r.owner_user_id == rig.user_id and r.requirement_id == rig.req_id
        assert r.retry_count is None and r.provider == "anthropic"
        assert r.model_requested == "claude-opus-5-5"
    first, second, third, fourth = rows
    assert second.purpose == "capability_generation" and second.attempt == 2
    u1 = usage[first.usage_id]  # type: ignore[index]
    assert (first.input_tokens, first.output_tokens) == (u1.input_tokens, u1.output_tokens)
    assert first.cost_usd == u1.cost_usd and first.cost_known and u1.cost_known
    assert first.model_actual == u1.response_model == "claude-opus-5-5"
    # The error: tokens and cost unknown on both sides, never a zero.
    u3 = usage[third.usage_id]  # type: ignore[index]
    assert third.cost_usd is None and not third.cost_known and third.input_tokens is None
    assert not u3.cost_known and not u3.tokens_known and u3.error == "rate_limited"
    assert fourth.error_code == "refused" and usage[fourth.usage_id].outcome == "refused"  # type: ignore[index]


async def test_budget_zero_refuses_before_any_client_call(rig: Rig) -> None:
    ai, fake = rig.ai([text_reply(GOOD)], BUILDER_AI_BUDGET_USD=Decimal(0))
    with forbid_model_calls() as guard:
        async with rig.maker() as db, db.begin():
            with pytest.raises(BuilderAiRefused) as err:
                await rig.call(ai, db)
    guard.assert_none()
    assert err.value.code == "budget_exhausted" and fake.calls == []
    (row,) = await _rows(rig)
    assert (row.result, row.error_code, row.usage_id, row.correlation_id) == (
        "blocked", "budget_exhausted", None, rig.cid
    )  # fmt: skip
    assert await _usage(rig) == {}


async def test_spent_builder_budget_blocks(rig: Rig) -> None:
    ai, fake = rig.ai([text_reply(GOOD)], BUILDER_AI_BUDGET_USD=Decimal("0.50"))
    async with rig.maker() as db, db.begin():
        db.add(Usage(agent="builder", budget="builder", model="claude-opus-5-5", outcome="ok",
                     cost_usd=Decimal("0.50")))  # fmt: skip
    async with rig.maker() as db:
        assert await ai.block(db, user_id=rig.user_id, ai_mode=AiMode.allowed) == (
            "budget_exhausted"
        )
    assert fake.calls == []


async def test_daily_limit(rig: Rig) -> None:
    ai, fake = rig.ai([text_reply(GOOD), text_reply(GOOD)], BUILDER_AI_CALLS_PER_DAY=2)
    async with rig.maker() as db, db.begin():
        await rig.call(ai, db)
        # A blocked call does not count toward the limit.
        with pytest.raises(BuilderAiRefused):
            await rig.call(ai, db, ai_mode=AiMode.off)
        await rig.call(ai, db)
        with pytest.raises(BuilderAiRefused) as err:
            await rig.call(ai, db)
    assert err.value.code == "daily_limit" and len(fake.calls) == 2
    assert [r.result for r in await _rows(rig)] == ["ok", "blocked", "ok", "blocked"]
    async with rig.maker() as db:
        assert await ai.calls_today(db, rig.user_id) == 2
        assert await ai.calls_today(db, uuid.uuid4()) == 0


async def test_usage_for_requirement_matches_ai_usage(rig: Rig) -> None:
    ai, _ = rig.ai([
        text_reply(GOOD, input_tokens=500, output_tokens=60),
        RateLimited("slow"),
        text_reply(GOOD, input_tokens=200, output_tokens=30),
    ])  # fmt: skip
    async with rig.maker() as db, db.begin():
        await rig.call(ai, db)
        with pytest.raises(BuilderAiRefused):
            await rig.call(ai, db, purpose="capability_generation")
        with pytest.raises(BuilderAiRefused):
            await rig.call(ai, db, ai_mode=AiMode.off)
    # A builder operation that rolls back loses its ai_calls row, never the ai.usage row.
    async with rig.maker() as db:
        await rig.call(ai, db)
        await db.rollback()

    async with rig.maker() as db:
        rep = await usage_for_requirement(db, rig.req_id, correlation_id=rig.cid)
        truth = await ai_usage_for(db, correlation_id=rig.cid)
    calls = rep["calls"]
    assert (calls["total"], calls["sent"], calls["blocked"]) == (3, 2, 1)
    assert calls["by_purpose"] == {"workflow_generation": 1, "capability_generation": 1}
    assert calls["by_result"] == {"ok": 1, "error": 1, "blocked": 1}
    assert calls["unknown_cost_count"] == 1
    assert rep["ai_usage"] == truth.as_dict()
    assert truth.calls == 3 and truth.unknown_count == 1
    assert rep["unlinked_usage_calls"] == 1
    # The committed rows' known figures equal ai.usage minus the rolled-back call's.
    usage = await _usage(rig)
    rolled = max(usage)
    assert Decimal(calls["cost_usd"]) == truth.cost_usd - usage[rolled].cost_usd
    assert calls["input_tokens"] == truth.input_tokens - usage[rolled].input_tokens == 500


async def test_execution_usage_is_zero_for_python_only_runs(rig: Rig) -> None:
    async with rig.maker() as db:
        rep = await execution_usage(db, [uuid.uuid4(), uuid.uuid4()])
    assert rep["runs"] == 2 and rep["calls"] == 0 and rep["python_only"] is True
    assert rep["cost_usd"] == "0"
