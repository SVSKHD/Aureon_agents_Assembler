"""Monthly AI budgets (docs/26-ai-providers.md).

Two caps apply to every Claude call, month to date on the Asia/Kolkata calendar:
AI_MONTHLY_BUDGET_USD for everything, and AI_AGENT_BUDGETS_USD for the budget the call is
charged to (investments, business, chat, reserve). Before a call the gateway RESERVES the
call's worst-case cost (whole prompt at the cache-write rate + every output token); the call
is refused when the reservation would cross either cap. After the call the row is settled to
the real cost. Reservations are taken under one Postgres advisory lock, so two calls at once
can never both slip under a cap. A reservation a crash never settled keeps counting its
worst case: the error is always on the safe side.

Attribution (Phase 2, docs/platform/AI_INVOCATION_ATTRIBUTION.md): every reservation also
records WHO and WHY from the bound trace context (app/plugins/context.py): correlation,
workflow, run, step and plugin-execution ids, the retry count, and the declared purpose /
necessity / category (`unspecified` / `required` / `workflow` or `other` when nothing was
declared). The provider is passed by the caller. A settlement says whether its tokens and cost
are KNOWN: an error before any response, a cancelled stream or a Claude CLI run without usage
keeps `tokens_known` / `cost_known` false, so a zero is never mistaken for "free".
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.ai import Usage
from app.plugins.context import AiAttribution, AiCategory, AiNecessity, AiPurpose, current

IST = ZoneInfo("Asia/Kolkata")
LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtext('ai_budget'))")
ZERO = Decimal(0)


def month_start(now: datetime | None = None) -> datetime:
    """The start of the current Asia/Kolkata calendar month, in UTC."""
    local = (now or datetime.now(UTC)).astimezone(IST)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def next_month_start(now: datetime | None = None) -> datetime:
    start = month_start(now).astimezone(IST)
    return (start + timedelta(days=32)).replace(day=1).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Spend:
    total: Decimal
    by_budget: Mapping[str, Decimal]


def shared_total(settings: Settings, spend: Spend) -> Decimal:
    """Month-to-date spend that counts toward AI_MONTHLY_BUDGET_USD: everything except metered
    budgets. With no metered budget (the default) this is simply spend.total."""
    metered = settings.ai_metered_budgets
    return spend.total - sum((spend.by_budget.get(b, ZERO) for b in metered), ZERO)


def refusal(
    settings: Settings, spend: Spend, budget: str, estimate: Decimal
) -> tuple[str, Decimal, Decimal] | None:
    """(which cap, its limit, already spent) when `estimate` more would cross a cap; else None.

    A metered budget (Settings.ai_metered_budgets; empty unless the owner opts in) is recorded
    like any other but has no cap, and its spend is left out of the shared monthly total so it
    can neither be stopped by the monthly cap nor use it up for everyone else."""
    metered = settings.ai_metered_budgets
    if budget in metered:
        return None
    total_cap = settings.AI_MONTHLY_BUDGET_USD
    shared = shared_total(settings, spend)
    if shared + estimate > total_cap:
        return "monthly", total_cap, shared
    agent_cap = _agent_cap(settings, budget)
    used = spend.by_budget.get(budget, ZERO)
    if used + estimate > agent_cap:
        return budget, agent_cap, used
    return None


def _agent_cap(settings: Settings, budget: str) -> Decimal:
    """A budget's monthly cap. The Trip Assistant's lives in the Places settings
    (PLACES_AI_BUDGET_USD), and Learning's, the Agent Builder's and Studio's in theirs: core
    config cannot gain budgets without changing a released plugin's integrity closure
    (app/places/settings.py)."""
    if budget == "places":
        from app.places.settings import places_settings

        return places_settings().PLACES_AI_BUDGET_USD
    if budget == "learning":
        from app.learning.settings import learning_settings

        return learning_settings().LEARNING_AI_BUDGET_USD
    if budget == "builder":
        from app.builder.settings import builder_settings

        return builder_settings().BUILDER_AI_BUDGET_USD
    if budget == "studio":
        from app.studio.settings import studio_settings

        studio = studio_settings()
        return studio.STUDIO_TEXT_BUDGET_USD + studio.STUDIO_IMAGE_BUDGET_USD
    return settings.AI_AGENT_BUDGETS_USD.get(budget, ZERO)


class BudgetExceeded(Exception):
    code = "budget_exceeded"

    def __init__(self, cap: str, limit: Decimal, spent: Decimal) -> None:
        name = "the monthly AI budget" if cap == "monthly" else f"the {cap} AI budget"
        super().__init__(
            f"{name} is used up for this month: ${spent:.2f} of ${limit:.2f} spent "
            f"(resets {next_month_start():%d %b %Y} IST)"
        )
        self.cap, self.limit, self.spent = cap, limit, spent


@dataclass(slots=True)
class Settlement:
    outcome: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Decimal = ZERO
    latency_ms: int = 0
    request_id: str | None = None
    stop_reason: str | None = None
    error: str | None = None
    # The model id the provider says answered (`model` on the row stays the requested one).
    response_model: str | None = None
    # False = the provider reported no usage / no billable cost: the numbers are unknowns
    # (a cost kept at the reserved worst case still counts toward the caps).
    tokens_known: bool = True
    cost_known: bool = True


# ai.usage.provider allows 'anthropic','gemini','openai','claude_cli','ollama' (migration 0043).
# The Gemini gateway's id is 'google' (the chat provider name, migration 0039).
USAGE_PROVIDERS = frozenset({"anthropic", "gemini", "openai", "claude_cli", "ollama"})
_PROVIDER_ALIASES = {"google": "gemini"}
# Providers recorded for attribution only. The Claude CLI runs on the owner's subscription:
# the cost its JSON envelope reports is notional, not billed through the API key, so it is
# stored (cost_usd, cost_known) but never counted toward the budget caps. Counting it would
# quietly use up the `reserve` budget that daily reports and the music re-rank depend on.
UNBUDGETED_PROVIDERS = frozenset({"claude_cli"})


def usage_provider(name: str) -> str:
    p = _PROVIDER_ALIASES.get(name, name)
    if p not in USAGE_PROVIDERS:
        raise ValueError(f"unknown AI provider {name!r} for ai.usage")
    return p


@dataclass(frozen=True, slots=True)
class UsageAttribution:
    """What ai.usage records about where a call came from and why (migration 0043)."""

    provider: str = "anthropic"
    correlation_id: Any = None
    workflow_id: str | None = None
    workflow_version: int | None = None
    run_id: Any = None
    step_id: Any = None
    execution_id: Any = None
    retry_count: int = 0
    purpose: str = AiPurpose.unspecified.value
    necessity: str = AiNecessity.required.value
    category: str = AiCategory.other.value

    def columns(self) -> dict[str, Any]:
        return {f: getattr(self, f) for f in self.__slots__}


def attribution(provider: str = "anthropic") -> UsageAttribution:
    """The bound trace context (app/plugins/context.py) as ai.usage columns. No context: no
    ids, purpose `unspecified`, category `other`."""
    ctx = current()
    prov = usage_provider(provider)
    if ctx is None:
        return UsageAttribution(provider=prov)
    ai = ctx.ai or AiAttribution(
        category=AiCategory.workflow if ctx.run_id is not None else AiCategory.other
    )
    return UsageAttribution(
        provider=prov,
        correlation_id=ctx.correlation_id,
        workflow_id=ctx.workflow_id,
        workflow_version=ctx.workflow_version,
        run_id=ctx.run_id,
        step_id=ctx.step_id,
        execution_id=ctx.execution_id,
        retry_count=ctx.retry_count,
        purpose=AiPurpose(ai.purpose).value,
        necessity=AiNecessity(ai.necessity).value,
        category=AiCategory(ai.category).value,
    )


def _settled_columns(s: Settlement) -> dict[str, Any]:
    return {
        "outcome": s.outcome,
        "input_tokens": s.input_tokens,
        "output_tokens": s.output_tokens,
        "cache_read_tokens": s.cache_read_tokens,
        "cache_write_tokens": s.cache_write_tokens,
        "cost_usd": s.cost_usd,
        "latency_ms": s.latency_ms,
        "request_id": s.request_id[:64] if s.request_id else None,
        "stop_reason": s.stop_reason[:32] if s.stop_reason else None,
        "error": s.error[:64] if s.error else None,
        "response_model": s.response_model[:64] if s.response_model else None,
        "tokens_known": s.tokens_known,
        "cost_known": s.cost_known,
    }


class UsageStore(Protocol):
    async def spend(self) -> Spend: ...

    async def reserve(
        self,
        settings: Settings,
        *,
        agent: str,
        budget: str,
        model: str,
        estimate: Decimal,
        conversation_id: object | None,
        provider: str = "anthropic",
    ) -> int: ...

    async def settle(self, reservation: int, s: Settlement) -> None: ...

    async def record(
        self,
        *,
        agent: str,
        budget: str,
        model: str,
        provider: str,
        settlement: Settlement,
        conversation_id: object | None = None,
    ) -> int: ...


class PgUsageStore:
    """ai.usage in Postgres: the real store."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self.maker = maker

    @staticmethod
    async def _spend(db: AsyncSession) -> Spend:
        rows = (
            await db.execute(
                select(Usage.budget, func.coalesce(func.sum(Usage.cost_usd), 0))
                .where(Usage.at >= month_start())
                .where(Usage.provider.notin_(UNBUDGETED_PROVIDERS))
                .group_by(Usage.budget)
            )
        ).all()
        by = {b: Decimal(v) for b, v in rows}
        return Spend(sum(by.values(), ZERO), by)

    async def spend(self) -> Spend:
        async with self.maker() as db:
            return await self._spend(db)

    async def reserve(
        self,
        settings: Settings,
        *,
        agent: str,
        budget: str,
        model: str,
        estimate: Decimal,
        conversation_id: object | None,
        provider: str = "anthropic",
    ) -> int:
        attr = attribution(provider)  # before the lock: a bad provider never waits on it
        async with self.maker() as db, db.begin():
            await db.execute(LOCK_SQL)
            why = refusal(settings, await self._spend(db), budget, estimate)
            if why is not None:
                raise BudgetExceeded(*why)
            row = Usage(
                agent=agent,
                budget=budget,
                model=model,
                conversation_id=conversation_id,
                outcome="reserved",
                cost_usd=estimate,
                **attr.columns(),
            )
            db.add(row)
            await db.flush()
            return int(row.id)

    async def settle(self, reservation: int, s: Settlement) -> None:
        async with self.maker() as db, db.begin():
            await db.execute(
                update(Usage).where(Usage.id == reservation).values(**_settled_columns(s))
            )

    async def record(
        self,
        *,
        agent: str,
        budget: str,
        model: str,
        provider: str,
        settlement: Settlement,
        conversation_id: object | None = None,
    ) -> int:
        """One already-finished call, written once: no reservation, no cap check (the Claude
        CLI, app/integrations/claude_cli.py). UNBUDGETED_PROVIDERS are left out of spend()."""
        attr = attribution(provider)
        async with self.maker() as db, db.begin():
            row = Usage(
                agent=agent,
                budget=budget,
                model=model[:64],
                conversation_id=conversation_id,
                **_settled_columns(settlement),
                **attr.columns(),
            )
            db.add(row)
            await db.flush()
            return int(row.id)


@dataclass
class MemoryUsageStore:
    """The same rules in memory (unit tests, and processes without a database)."""

    rows: dict[int, tuple[str, Decimal, Settlement | None]] = field(default_factory=dict)
    # Per row: agent, requested model and the UsageAttribution, as PgUsageStore writes them.
    meta: dict[int, dict[str, Any]] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def spend(self) -> Spend:
        by: dict[str, Decimal] = {}
        for rid, (budget, reserved, settled) in self.rows.items():
            meta = self.meta.get(rid)
            if meta is not None and meta["attribution"].provider in UNBUDGETED_PROVIDERS:
                continue
            by[budget] = by.get(budget, ZERO) + (settled.cost_usd if settled else reserved)
        return Spend(sum(by.values(), ZERO), by)

    async def reserve(
        self,
        settings: Settings,
        *,
        agent: str,
        budget: str,
        model: str,
        estimate: Decimal,
        conversation_id: object | None,
        provider: str = "anthropic",
    ) -> int:
        attr = attribution(provider)
        async with self._lock:
            why = refusal(settings, await self.spend(), budget, estimate)
            if why is not None:
                raise BudgetExceeded(*why)
            rid = next(self._ids)
            self.rows[rid] = (budget, estimate, None)
            self.meta[rid] = {"agent": agent, "model": model, "attribution": attr}
            return rid

    async def settle(self, reservation: int, s: Settlement) -> None:
        budget, reserved, _ = self.rows[reservation]
        self.rows[reservation] = (budget, reserved, s)

    async def record(
        self,
        *,
        agent: str,
        budget: str,
        model: str,
        provider: str,
        settlement: Settlement,
        conversation_id: object | None = None,
    ) -> int:
        attr = attribution(provider)
        async with self._lock:
            rid = next(self._ids)
            self.rows[rid] = (budget, settlement.cost_usd, settlement)
            self.meta[rid] = {"agent": agent, "model": model, "attribution": attr}
            return rid


__all__ = [
    "UNBUDGETED_PROVIDERS",
    "USAGE_PROVIDERS",
    "BudgetExceeded",
    "MemoryUsageStore",
    "PgUsageStore",
    "Settlement",
    "Spend",
    "UsageAttribution",
    "UsageStore",
    "attribution",
    "month_start",
    "next_month_start",
    "refusal",
    "usage_provider",
]
