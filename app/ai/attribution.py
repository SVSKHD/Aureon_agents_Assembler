"""AI-invocation accounting per execution, and the zero-model-call guard (Phase 2,
docs/platform/AI_INVOCATION_ATTRIBUTION.md, ZERO_TOKEN_EXECUTION_REPORT.md).

- `ai_usage_for(db, execution_id=..., run_id=..., correlation_id=...)` counts the ai.usage rows
  attributed to a plugin execution, an orch run or a correlation id (app/ai/budget.py writes
  the ids from the bound trace context). The plugin executor uses it to fill
  `plugins.executions.ai_calls` / `python_only` from real rows, not from a claim.
- `forbid_model_calls()` makes every model path raise AssertionError and counts the attempts:
  the Claude gateway (`ClaudeGateway.call`), the Gemini / OpenAI gateways
  (`HttpTextProvider.stream`, their only request path), the Anthropic SDK's message endpoints
  (a direct client use that bypassed the gateway) and the Claude CLI (`ClaudeCLI.run`; the
  `--version` availability check is not a model call and stays allowed). Tests and
  verification scripts wrap python-only execution in it; an attempt swallowed by a caller's
  `except Exception` is still counted.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai import Usage

FORBIDDEN_MESSAGE = "model call during python-only execution"
ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class AiUsageSummary:
    """ai.usage rows for one scope. `cost_usd` sums only rows whose cost is known; rows whose
    tokens or cost are unknown are counted in `unknown_count` (their held worst case, if any,
    in `unknown_cost_usd`), never folded in as zero."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Decimal = ZERO
    unknown_count: int = 0
    unknown_cost_usd: Decimal = ZERO
    by_purpose: dict[str, int] = field(default_factory=dict)
    by_provider: dict[str, int] = field(default_factory=dict)

    @property
    def python_only(self) -> bool:
        return self.calls == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cost_usd": str(self.cost_usd),
            "unknown_count": self.unknown_count,
            "unknown_cost_usd": str(self.unknown_cost_usd),
            "by_purpose": dict(self.by_purpose),
            "by_provider": dict(self.by_provider),
        }


def _scoped(
    stmt: Select[Any],
    execution_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
    correlation_id: uuid.UUID | None,
) -> Select[Any]:
    conds = []
    if execution_id is not None:
        conds.append(Usage.execution_id == execution_id)
    if run_id is not None:
        conds.append(Usage.run_id == run_id)
    if correlation_id is not None:
        conds.append(Usage.correlation_id == correlation_id)
    if not conds:
        raise ValueError("ai_usage_for needs execution_id, run_id or correlation_id")
    return stmt.where(and_(*conds))


async def ai_usage_for(
    db: AsyncSession,
    *,
    execution_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    correlation_id: uuid.UUID | None = None,
) -> AiUsageSummary:
    """Every ai.usage row attributed to the scope (all given ids must match). A reservation
    not yet settled counts as a call with unknown tokens."""
    unknown = (
        (Usage.tokens_known.is_(False))
        | (Usage.cost_known.is_(False))
        | (Usage.outcome == "reserved")
    )
    tok_known = Usage.tokens_known.is_(True) & (Usage.outcome != "reserved")
    totals = (
        await db.execute(
            _scoped(
                select(
                    func.count(),
                    # tokens: known rows only (an unknown row's stored numbers are partial)
                    func.coalesce(func.sum(case((tok_known, Usage.input_tokens), else_=0)), 0),
                    func.coalesce(func.sum(case((tok_known, Usage.output_tokens), else_=0)), 0),
                    func.coalesce(func.sum(case((tok_known, Usage.cache_read_tokens), else_=0)), 0),
                    func.coalesce(
                        func.sum(case((tok_known, Usage.cache_write_tokens), else_=0)), 0
                    ),
                    func.coalesce(func.sum(case((unknown, 0), else_=Usage.cost_usd)), 0),
                    func.coalesce(func.sum(case((unknown, 1), else_=0)), 0),
                    func.coalesce(func.sum(case((unknown, Usage.cost_usd), else_=0)), 0),
                ),
                execution_id,
                run_id,
                correlation_id,
            )
        )
    ).one()
    purposes = (
        await db.execute(
            _scoped(
                select(Usage.purpose, func.count()).group_by(Usage.purpose),
                execution_id,
                run_id,
                correlation_id,
            )
        )
    ).all()
    providers = (
        await db.execute(
            _scoped(
                select(Usage.provider, func.count()).group_by(Usage.provider),
                execution_id,
                run_id,
                correlation_id,
            )
        )
    ).all()
    return AiUsageSummary(
        calls=int(totals[0]),
        input_tokens=int(totals[1]),
        output_tokens=int(totals[2]),
        cache_read_tokens=int(totals[3]),
        cache_write_tokens=int(totals[4]),
        cost_usd=Decimal(totals[5]),
        unknown_count=int(totals[6]),
        unknown_cost_usd=Decimal(totals[7]),
        by_purpose={str(p): int(n) for p, n in purposes},
        by_provider={str(p): int(n) for p, n in providers},
    )


# --- the zero-model-call guard ----------------------------------------------------------------


@dataclass(slots=True)
class ModelCallGuard:
    """What `forbid_model_calls()` saw: one entry per attempted model call (its path)."""

    attempts: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.attempts)

    def assert_none(self) -> None:
        assert not self.attempts, f"{FORBIDDEN_MESSAGE}: {self.attempts}"


def _targets() -> list[tuple[Any, str, str]]:
    """(owner, attribute, label) of every model-call entry point."""
    from app.ai.gateway import ClaudeGateway, sdk_message_endpoints
    from app.ai.providers.base import HttpTextProvider
    from app.integrations.claude_cli import ClaudeCLI

    sdk = [(cls, m, f"anthropic.{cls.__name__}.{m}") for cls, m in sdk_message_endpoints()]
    return [
        (ClaudeGateway, "call", "claude_gateway.call"),
        (HttpTextProvider, "stream", "http_provider.stream"),
        *sdk,
        (ClaudeCLI, "run", "claude_cli.run"),
    ]


def _blocked(guard: ModelCallGuard, label: str, is_async: bool) -> Any:
    def refuse() -> None:
        guard.attempts.append(label)
        raise AssertionError(f"{FORBIDDEN_MESSAGE} ({label})")

    if is_async:

        async def async_blocked(*_a: Any, **_k: Any) -> Any:
            refuse()

        return async_blocked

    def blocked(*_a: Any, **_k: Any) -> Any:
        refuse()

    return blocked


# Methods called with `await` (the rest, like messages.stream(), return a context manager
# synchronously and must refuse at call time, not later).
_ASYNC = {"claude_gateway.call", "http_provider.stream", "anthropic.AsyncMessages.create",
          "claude_cli.run"}  # fmt: skip


@contextlib.contextmanager
def forbid_model_calls() -> Iterator[ModelCallGuard]:
    """Inside the block every model path raises AssertionError(FORBIDDEN_MESSAGE) and is
    counted on the yielded guard. Patches are class-level and restored on exit."""
    guard = ModelCallGuard()
    saved: list[tuple[Any, str, Any]] = []
    try:
        for owner, attr, label in _targets():
            saved.append((owner, attr, owner.__dict__[attr]))
            setattr(owner, attr, _blocked(guard, label, label in _ASYNC))
        yield guard
    finally:
        for owner, attr, original in reversed(saved):
            setattr(owner, attr, original)


__all__ = [
    "FORBIDDEN_MESSAGE",
    "AiUsageSummary",
    "ModelCallGuard",
    "ai_usage_for",
    "forbid_model_calls",
]
