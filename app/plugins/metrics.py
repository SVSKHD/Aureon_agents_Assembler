"""Usage, reuse and zero-token metrics, computed only from durable rows
(plugins.executions, orch.tasks, ai.usage). There are no in-memory counters: every number here
can be re-derived with SQL by anyone auditing it (docs/platform/ZERO_TOKEN_EXECUTION_REPORT.md).

Definitions:

* executions: rows in plugins.executions (one per attempt), `ran` = status != refused;
* python_only: ran (finished) and no ai.usage row carries the execution id; ai_assisted: ran
  (finished) with >= 1. Computed from ai.usage at query time, NOT from the executions columns
  `python_only` / `ai_calls`, which are the at-finish snapshot (an AI call attributed to the
  execution after it finished, e.g. a late settle, flips the analytics but not the snapshot);
* AI tokens: summed over rows with `tokens_known` only, plus the COUNT of rows whose tokens
  are unknown (never folded into 0);
* reuse of a version: distinct correlation ids (runs) and distinct workflows that ran it;
* AI dependency ratio: ai_assisted / ran, `ran` = finished executions (not refused, not
  running); None when nothing finished;
* AI cost: the sum of `cost_usd` over rows whose cost is known and settled, plus the COUNT of
  rows whose cost is unknown (cost_known = false or still `reserved`). Unknown is never 0;
* estimated_avoided_ai_calls: SUCCEEDED python-only executions of versions declaring
  `replaces_ai_purpose` (a failed run avoided nothing). It is an ESTIMATE (one avoided call
  per execution), labelled as such.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai import Usage
from app.models.orch import OrchTask
from app.models.plugins import PluginExecution, PluginVersion


@dataclass
class Scope:
    """Whose rows count: `user_id=None` = everyone (admin)."""

    user_id: uuid.UUID | None = None
    since: datetime | None = None
    until: datetime | None = None
    plugin_id: str | None = None
    workflow_id: str | None = None


def _exec_conds(s: Scope) -> list[Any]:
    c: list[Any] = []
    if s.user_id is not None:
        c.append(PluginExecution.user_id == s.user_id)
    if s.since is not None:
        c.append(PluginExecution.started_at >= s.since)
    if s.until is not None:
        c.append(PluginExecution.started_at < s.until)
    if s.plugin_id is not None:
        c.append(PluginExecution.plugin_id == s.plugin_id)
    if s.workflow_id is not None:
        c.append(PluginExecution.workflow_id == s.workflow_id)
    return c


def usage_conds(s: Scope) -> list[Any]:
    """ai.usage has no user column: a user sees the calls attributed to their own runs or
    executions; an admin sees every call."""
    c: list[Any] = []
    if s.user_id is not None:
        own_runs = select(OrchTask.id).where(OrchTask.owner_user_id == s.user_id)
        own_execs = select(PluginExecution.id).where(PluginExecution.user_id == s.user_id)
        c.append(or_(Usage.run_id.in_(own_runs), Usage.execution_id.in_(own_execs)))
    if s.since is not None:
        c.append(Usage.at >= s.since)
    if s.until is not None:
        c.append(Usage.at < s.until)
    if s.workflow_id is not None:
        c.append(Usage.workflow_id == s.workflow_id)
    return c


# An execution is AI-assisted iff any ai.usage row references it (the live truth).
_HAS_AI = exists().where(Usage.execution_id == PluginExecution.id)
HAS_AI = _HAS_AI  # public: the observatory filters use the same definition
_FINISHED_RAN = PluginExecution.status.not_in(("refused", "running"))
_PY_ONLY = and_(_FINISHED_RAN, ~_HAS_AI)
_AI_ASSISTED = and_(_FINISHED_RAN, _HAS_AI)


@dataclass
class Totals:
    executions: int = 0
    ran: int = 0
    python_only: int = 0
    ai_assisted: int = 0
    failed: int = 0
    by_status: dict[str, int] = field(default_factory=dict)


async def totals(db: AsyncSession, s: Scope) -> Totals:
    rows = (
        await db.execute(
            select(
                PluginExecution.status,
                func.count(),
                func.count().filter(_PY_ONLY),
                func.count().filter(_AI_ASSISTED),
            )
            .where(*_exec_conds(s))
            .group_by(PluginExecution.status)
        )
    ).all()
    t = Totals()
    for status, n, py, ai in rows:
        t.by_status[status] = int(n)
        t.executions += int(n)
        if status not in ("refused", "running"):  # ratios: finished executions only
            t.ran += int(n)
            t.python_only += int(py)
            t.ai_assisted += int(ai)
        if status in ("failed", "timed_out"):
            t.failed += int(n)
    return t


@dataclass
class PluginUsage:
    plugin_id: str
    plugin_version: str
    executions: int
    succeeded: int
    failed: int
    python_only: int
    distinct_runs: int
    distinct_workflows: int
    success_rate: float | None
    p50_ms: float | None
    p95_ms: float | None
    replaces_ai_purpose: str | None


async def per_plugin(db: AsyncSession, s: Scope) -> list[PluginUsage]:
    ran = PluginExecution.status != "refused"
    rows = (
        await db.execute(
            select(
                PluginExecution.plugin_id,
                PluginExecution.plugin_version,
                func.count().filter(ran),
                func.count().filter(PluginExecution.status == "succeeded"),
                func.count().filter(PluginExecution.status.in_(("failed", "timed_out"))),
                func.count().filter(_PY_ONLY),
                func.count(func.distinct(PluginExecution.correlation_id)).filter(ran),
                func.count(func.distinct(PluginExecution.workflow_id)).filter(ran),
                func.percentile_cont(0.5).within_group(PluginExecution.duration_ms).filter(ran),
                func.percentile_cont(0.95).within_group(PluginExecution.duration_ms).filter(ran),
                PluginVersion.replaces_ai_purpose,
            )
            .join(
                PluginVersion,
                and_(
                    PluginVersion.plugin_id == PluginExecution.plugin_id,
                    PluginVersion.version == PluginExecution.plugin_version,
                ),
            )
            .where(*_exec_conds(s))
            .group_by(
                PluginExecution.plugin_id,
                PluginExecution.plugin_version,
                PluginVersion.replaces_ai_purpose,
            )
            .order_by(PluginExecution.plugin_id, PluginExecution.plugin_version)
        )
    ).all()
    out: list[PluginUsage] = []
    for pid, ver, n, ok, bad, py, runs, wfs, p50, p95, replaces in rows:
        out.append(
            PluginUsage(
                plugin_id=pid,
                plugin_version=ver,
                executions=int(n),
                succeeded=int(ok),
                failed=int(bad),
                python_only=int(py),
                distinct_runs=int(runs),
                distinct_workflows=int(wfs),
                success_rate=(int(ok) / int(n)) if n else None,
                p50_ms=float(p50) if p50 is not None else None,
                p95_ms=float(p95) if p95 is not None else None,
                replaces_ai_purpose=replaces,
            )
        )
    return out


@dataclass
class AiBreakdown:
    key: str
    calls: int
    input_tokens: int
    output_tokens: int
    tokens_unknown_calls: int
    cost_known_usd: Decimal
    cost_unknown_calls: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


_UNKNOWN_COST = or_(Usage.cost_known.is_(False), Usage.outcome == "reserved")
_KNOWN_TOKENS = Usage.tokens_known.is_(True)


async def ai_breakdown(db: AsyncSession, s: Scope, *, by: str) -> list[AiBreakdown]:
    """AI calls grouped by `purpose`, `category` or `provider`. A model refusal
    (outcome `refused`, stop_reason "refusal") is a real, billed call and is counted."""
    col = {"purpose": Usage.purpose, "category": Usage.category, "provider": Usage.provider}[by]
    rows = (
        await db.execute(
            select(
                col,
                func.count(),
                func.coalesce(func.sum(Usage.input_tokens).filter(_KNOWN_TOKENS), 0),
                func.coalesce(func.sum(Usage.output_tokens).filter(_KNOWN_TOKENS), 0),
                func.count().filter(Usage.tokens_known.is_(False)),
                func.coalesce(func.sum(Usage.cache_read_tokens).filter(_KNOWN_TOKENS), 0),
                func.coalesce(func.sum(Usage.cache_write_tokens).filter(_KNOWN_TOKENS), 0),
                func.coalesce(func.sum(case((_UNKNOWN_COST, Decimal(0)), else_=Usage.cost_usd)), 0),
                func.count().filter(_UNKNOWN_COST),
            )
            .where(*usage_conds(s))
            .group_by(col)
            .order_by(col)
        )
    ).all()
    return [
        AiBreakdown(str(k), int(n), int(i), int(o), int(tu), Decimal(c), int(cu), int(cr), int(cw))
        for k, n, i, o, tu, cr, cw, c, cu in rows
    ]


async def avoided_estimate(db: AsyncSession, s: Scope) -> int:
    n = await db.scalar(
        select(func.count())
        .select_from(PluginExecution)
        .join(
            PluginVersion,
            and_(
                PluginVersion.plugin_id == PluginExecution.plugin_id,
                PluginVersion.version == PluginExecution.plugin_version,
            ),
        )
        .where(
            ~_HAS_AI,
            PluginExecution.status == "succeeded",
            PluginVersion.replaces_ai_purpose.is_not(None),
            *_exec_conds(s),
        )
    )
    return int(n or 0)


@dataclass
class Summary:
    totals: Totals
    ai_dependency_ratio: float | None
    plugins: list[PluginUsage]
    ai_by_purpose: list[AiBreakdown]
    ai_by_category: list[AiBreakdown]
    ai_calls: int
    ai_cost_known_usd: Decimal
    ai_cost_unknown_calls: int
    ai_input_tokens: int
    ai_output_tokens: int
    ai_cache_read_tokens: int
    ai_cache_write_tokens: int
    ai_unknown_token_calls: int
    estimated_avoided_ai_calls: int
    duration_p50_ms: float | None
    duration_p95_ms: float | None


async def summary(db: AsyncSession, s: Scope) -> Summary:
    t = await totals(db, s)
    plugins = await per_plugin(db, s)
    by_purpose = await ai_breakdown(db, s, by="purpose")
    by_category = await ai_breakdown(db, s, by="category")
    p50, p95 = (
        await db.execute(
            select(
                func.percentile_cont(0.5).within_group(PluginExecution.duration_ms),
                func.percentile_cont(0.95).within_group(PluginExecution.duration_ms),
            ).where(PluginExecution.status != "refused", *_exec_conds(s))
        )
    ).one()
    return Summary(
        totals=t,
        ai_dependency_ratio=(t.ai_assisted / t.ran) if t.ran else None,
        plugins=plugins,
        ai_by_purpose=by_purpose,
        ai_by_category=by_category,
        ai_calls=sum(b.calls for b in by_purpose),
        ai_cost_known_usd=sum((b.cost_known_usd for b in by_purpose), Decimal(0)),
        ai_cost_unknown_calls=sum(b.cost_unknown_calls for b in by_purpose),
        ai_input_tokens=sum(b.input_tokens for b in by_purpose),
        ai_output_tokens=sum(b.output_tokens for b in by_purpose),
        ai_cache_read_tokens=sum(b.cache_read_tokens for b in by_purpose),
        ai_cache_write_tokens=sum(b.cache_write_tokens for b in by_purpose),
        ai_unknown_token_calls=sum(b.tokens_unknown_calls for b in by_purpose),
        estimated_avoided_ai_calls=await avoided_estimate(db, s),
        duration_p50_ms=float(p50) if p50 is not None else None,
        duration_p95_ms=float(p95) if p95 is not None else None,
    )


async def failures(
    db: AsyncSession, s: Scope, limit: int = 20
) -> list[tuple[str | None, str | None, int]]:
    """Failed/timed-out/refused executions by (error class, code), most frequent first."""
    rows = (
        await db.execute(
            select(PluginExecution.error_class, PluginExecution.error_code, func.count())
            .where(PluginExecution.status.in_(("failed", "timed_out", "refused")), *_exec_conds(s))
            .group_by(PluginExecution.error_class, PluginExecution.error_code)
            .order_by(func.count().desc(), PluginExecution.error_class, PluginExecution.error_code)
            .limit(limit)
        )
    ).all()
    return [(c, code, int(n)) for c, code, n in rows]
