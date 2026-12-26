"""Phase 5, Workstream C: the builder's daily AI call limit is atomic (migration 0056).

Many requests at once, from separate connections and from separate OS processes, never send
more than BUILDER_AI_CALLS_PER_DAY calls; a builder operation that rolls back still uses its
reservation; a reservation that was never settled (a crash) keeps counting; a pre-send gateway
refusal gives its reservation back; settled reservations cannot change; the migration's
downgrade drops only an empty table and refuses otherwise. Claude is a scripted fake: no real
model call is made."""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
import textwrap
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.budget import PgUsageStore
from app.ai.gateway import BudgetRefused, ClaudeGateway
from app.builder.ai import BuilderAi, ist_day
from app.builder.ai_types import BuilderAiRefused
from app.builder.contracts import AiMode
from app.builder.settings import BuilderSettings, set_builder_settings
from app.core.config import Settings
from app.models.auth import User
from app.models.builder import BuilderAiCall, BuilderAiReservation, BuilderRequirement
from tests.conftest import TEST_DATABASE_URL
from tests.fake_claude import FakeClaude, text_reply

pytestmark = pytest.mark.db
ROOT = Path(__file__).resolve().parents[1]
KEY = "sk-ant-api03-" + "e" * 40
GOOD = '{"name": "daily"}'
LIMIT = 3


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


def _bs(**over: Any) -> BuilderSettings:
    base: dict[str, Any] = {
        "BUILDER_ENABLED": True,
        "BUILDER_AI_ENABLED": True,
        "BUILDER_AI_BUDGET_USD": Decimal("5"),
        "BUILDER_AI_CALLS_PER_DAY": LIMIT,
    }
    return BuilderSettings(_env_file=None, **{**base, **over})  # type: ignore[call-arg]


class SlowClaude(FakeClaude):
    """Every reply takes a while, so concurrent callers overlap inside the call."""

    def __init__(self, n: int) -> None:
        super().__init__([text_reply(GOOD) for _ in range(n)])
        inner = self.messages

        class _Slow:
            def stream(self, **params: Any) -> Any:
                s = inner.stream(**params)
                enter = s.__aenter__

                async def slow_enter() -> Any:
                    await asyncio.sleep(0.05)
                    return await enter()

                s.__aenter__ = slow_enter  # type: ignore[method-assign]
                return s

        self.messages = _Slow()  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    yield
    set_builder_settings(None)


@dataclass
class Rig:
    maker: async_sessionmaker[AsyncSession]
    user_id: uuid.UUID
    req_id: uuid.UUID
    core: Settings

    def ai(self, fake: FakeClaude, **over: Any) -> BuilderAi:
        b = _bs(**over)
        set_builder_settings(b)
        gw = ClaudeGateway(self.core, PgUsageStore(self.maker), client=fake)
        return BuilderAi(gw, settings=b, core_settings=self.core)

    async def call(self, ai: BuilderAi, db: AsyncSession) -> Any:
        return await ai.call_json(
            db,
            user_id=self.user_id,
            ai_mode=AiMode.allowed,
            purpose="workflow_generation",
            reason="no catalogue workflow matches",
            model_cls=Out,
            system="Design a workflow as ONE JSON object.",
            prompt="summarise my day",
            requirement_id=self.req_id,
        )


@pytest.fixture
async def rig(db_clean: str, settings: Settings) -> AsyncIterator[Rig]:
    engine = create_async_engine(db_clean, pool_size=20)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        u = User(email="builder-daily@spasta.online", password_hash="x", role_id=2)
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
        ids = (u.id, req.id)
    core = settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
    try:
        yield Rig(maker, ids[0], ids[1], core)
    finally:
        await engine.dispose()


async def _reservations(rig: Rig) -> list[BuilderAiReservation]:
    async with rig.maker() as db:
        q = select(BuilderAiReservation).order_by(BuilderAiReservation.id)
        return list((await db.execute(q)).scalars())


async def _attempt(rig: Rig, ai: BuilderAi) -> str:
    async with rig.maker() as db, db.begin():
        try:
            await rig.call(ai, db)
        except BuilderAiRefused as exc:
            return exc.code
    return "ok"


async def test_concurrent_requests_never_exceed_the_daily_limit(rig: Rig) -> None:
    fake = SlowClaude(LIMIT * 3)
    ai = rig.ai(fake)
    # Every request passes the early check before any of them reserves.
    async with rig.maker() as db:
        assert await ai.block(db, user_id=rig.user_id, ai_mode=AiMode.allowed) is None

    outcomes = await asyncio.gather(*(_attempt(rig, ai) for _ in range(LIMIT * 3)))

    assert sorted(outcomes) == ["daily_limit"] * (LIMIT * 2) + ["ok"] * LIMIT
    assert len(fake.calls) == LIMIT
    res = await _reservations(rig)
    assert [r.state for r in res] == ["sent"] * LIMIT
    assert all(r.usage_id is not None and r.call_id is not None for r in res)
    assert {r.day for r in res} == {ist_day(ai.clock())}
    async with rig.maker() as db:
        assert await ai.calls_today(db, rig.user_id) == LIMIT
        q = select(BuilderAiCall.result, BuilderAiCall.error_code)
        rows = (await db.execute(q)).all()
    assert sorted(rows, key=str) == sorted(
        [("ok", None)] * LIMIT + [("blocked", "daily_limit")] * (LIMIT * 2), key=str
    )


async def test_separate_processes_share_the_limit(rig: Rig, settings: Settings) -> None:
    """Eight OS processes, each with its own engine, reserve at once: exactly LIMIT win."""
    script = textwrap.dedent(
        """
        import asyncio, sys, uuid
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from app.builder.ai import BuilderAi
        from app.builder.settings import BuilderSettings

        async def main() -> None:
            engine = create_async_engine(sys.argv[1])
            maker = async_sessionmaker(engine, expire_on_commit=False)
            bs = BuilderSettings(_env_file=None, BUILDER_AI_CALLS_PER_DAY=int(sys.argv[3]))
            ai = BuilderAi(None, settings=bs, maker=maker)
            async with maker() as db:
                rid = await ai.reserve(db, user_id=uuid.UUID(sys.argv[2]),
                                       purpose="workflow_generation", correlation_id=None)
            await engine.dispose()
            print("won" if rid is not None else "refused")

        asyncio.run(main())
        """
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    args = [str(TEST_DATABASE_URL), str(rig.user_id), str(LIMIT)]
    procs = [
        await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            script,
            *args,
            cwd=ROOT,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        for _ in range(8)
    ]
    outs = []
    for p in procs:
        out, err = await asyncio.wait_for(p.communicate(), timeout=120)
        assert p.returncode == 0, err.decode()[-2000:]
        outs.append(out.decode().strip())
    assert sorted(outs) == ["refused"] * (8 - LIMIT) + ["won"] * LIMIT
    assert [r.state for r in await _reservations(rig)] == ["reserved"] * LIMIT


async def test_a_rolled_back_operation_still_uses_its_call(rig: Rig) -> None:
    fake = SlowClaude(2)
    ai = rig.ai(fake, BUILDER_AI_CALLS_PER_DAY=1)
    async with rig.maker() as db:
        await rig.call(ai, db)
        await db.rollback()  # the builder operation fails after the model answered
    async with rig.maker() as db:
        assert (await db.execute(select(BuilderAiCall))).first() is None
        assert await ai.calls_today(db, rig.user_id) == 1
    assert await _attempt(rig, ai) == "daily_limit"
    assert len(fake.calls) == 1
    (r,) = await _reservations(rig)
    assert r.state == "sent" and r.usage_id is not None


async def test_unsettled_reservations_keep_counting(rig: Rig) -> None:
    fake = SlowClaude(1)
    ai = rig.ai(fake, BUILDER_AI_CALLS_PER_DAY=2)
    async with rig.maker() as db:
        for _ in range(2):  # a process that died between reserve and settle, twice
            assert await ai.reserve(db, user_id=rig.user_id, purpose="workflow_generation",
                                    correlation_id=None) is not None  # fmt: skip
    assert await _attempt(rig, ai) == "daily_limit"
    assert fake.calls == []
    # Yesterday's reservations do not count today.
    async with rig.maker() as db, db.begin():
        await db.execute(text("UPDATE builder.ai_reservations SET state = 'sent'"))
    async with rig.maker() as db, db.begin():
        await db.execute(text("ALTER TABLE builder.ai_reservations DISABLE TRIGGER USER"))
        await db.execute(text("UPDATE builder.ai_reservations SET day = day - 1"))
        await db.execute(text("ALTER TABLE builder.ai_reservations ENABLE TRIGGER USER"))
    assert await _attempt(rig, ai) == "ok"


async def test_a_pre_send_refusal_gives_the_reservation_back(rig: Rig) -> None:
    # A builder cap below the call's worst-case estimate: the gateway refuses at its own
    # reservation, before the client is touched (no ai.usage row).
    fake = FakeClaude([text_reply(GOOD)])
    tight = rig.ai(fake, BUILDER_AI_CALLS_PER_DAY=1, BUILDER_AI_BUDGET_USD=Decimal("0.00001"))
    assert await _attempt(rig, tight) == "budget_exceeded"
    assert fake.calls == []
    assert await _attempt(rig, rig.ai(fake, BUILDER_AI_CALLS_PER_DAY=1)) == "ok"
    assert [r.state for r in await _reservations(rig)] == ["released", "sent"]


async def test_a_failure_after_the_send_keeps_the_reservation(rig: Rig) -> None:
    fake = FakeClaude([BudgetRefused("raised by the client"), text_reply(GOOD)])
    ai = rig.ai(fake, BUILDER_AI_CALLS_PER_DAY=1)
    assert await _attempt(rig, ai) == "budget_exceeded"
    assert await _attempt(rig, ai) == "daily_limit"
    (r,) = await _reservations(rig)
    assert r.state == "sent" and r.usage_id is not None


async def test_settled_reservations_are_immutable(rig: Rig) -> None:
    ai = rig.ai(SlowClaude(1))
    assert await _attempt(rig, ai) == "ok"
    for sql in (
        "UPDATE builder.ai_reservations SET state = 'released'",
        "UPDATE builder.ai_reservations SET state = 'reserved'",
    ):
        async with rig.maker() as db:
            with pytest.raises(DBAPIError, match="settled once"):
                await db.execute(text(sql))
    async with rig.maker() as db, db.begin():
        rid = await ai.reserve(db, user_id=rig.user_id, purpose="workflow_generation",
                               correlation_id=None)  # fmt: skip
    async with rig.maker() as db:
        with pytest.raises(DBAPIError, match="settled once"):
            await db.execute(
                text(f"UPDATE builder.ai_reservations SET day = day - 1 WHERE id = {rid}")
            )


# --- the migration -------------------------------------------------------------------------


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
    name = f"aureon_c_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    _psql(f"{server}/postgres", f'CREATE DATABASE "{name}"')
    try:
        yield TEST_DATABASE_URL.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _psql(f"{server}/postgres", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_downgrade_keeps_data(scratch: str) -> None:
    """keep_data (ROLLBACK_SAFETY): with reservations the downgrade refuses and changes
    nothing; empty, it drops the table and the next upgrade recreates it."""
    pg = scratch.replace("+asyncpg", "")
    up = _alembic(scratch, "upgrade", "0056")
    assert up.returncode == 0, up.stderr[-3000:]
    user = "00000000-0000-4000-8000-0000000000c5"
    _psql(pg, f"INSERT INTO core.users (id, email, password_hash, role_id) VALUES ('{user}', "
              "'c5@example.invalid', 'x', (SELECT min(id) FROM core.roles))")  # fmt: skip
    _psql(pg, "INSERT INTO builder.ai_reservations (owner_user_id, day, purpose, state) "
              f"VALUES ('{user}', current_date, 'workflow_generation', 'sent')")  # fmt: skip

    refused = _alembic(scratch, "downgrade", "0054")
    assert refused.returncode != 0
    assert "refusing to drop it" in refused.stderr
    assert _psql(pg, "SELECT version_num FROM public.aureon_alembic_version") == "0056"
    assert _psql(pg, "SELECT count(*) FROM builder.ai_reservations") == "1"

    _psql(pg, "DELETE FROM builder.ai_reservations")
    down = _alembic(scratch, "downgrade", "0054")
    assert down.returncode == 0, down.stderr[-3000:]
    assert _psql(pg, "SELECT to_regclass('builder.ai_reservations') IS NULL") == "t"
    assert _psql(pg, "SELECT count(*) FROM pg_proc WHERE proname = "
                     "'ai_reservation_settle_once'") == "0"  # fmt: skip
    again = _alembic(scratch, "upgrade", "head")
    assert again.returncode == 0, again.stderr[-3000:]
    assert _psql(pg, "SELECT to_regclass('builder.ai_reservations') IS NOT NULL") == "t"
