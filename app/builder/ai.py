"""The Agent Builder's only path to a model (Phase 4, Workstream F; docs/platform/
PHASE_4_ARCHITECTURE.md section 2 F). Implements `app.builder.ai_types.BuilderAiLike`.

Gate chain (`block`), cheapest first; no prompt is built and nothing touches the network:

1. `ai_mode == off`                                   -> `request_ai_off`
2. `BUILDER_AI_ENABLED` false                          -> `builder_ai_disabled`
3. the `claude` agent paused by an admin (the same `app.state.agent_paused[CLAUDE.id]` flag
   `/api/v1/ai` checks; the builder has no agent of its own) -> `ai_paused`
4. no gateway, or the gateway has no API key           -> `ai_not_configured`
5. `BUILDER_AI_BUDGET_USD == 0`, or the month-to-date spend (the gateway store's `spend()`,
   the same Asia/Kolkata month the reservation uses) has reached the `builder` cap or the
   shared monthly cap (`budget.refusal`)               -> `budget_exhausted`
6. the user's sent builder calls today (Asia/Kolkata day) >= `BUILDER_AI_CALLS_PER_DAY`
                                                       -> `daily_limit`

A "sent" call, for the daily limit, is a `builder.ai_calls` row of the user with a non-null
`usage_id`: the gateway reserved an ai.usage row for it, i.e. the request was priced, passed the
budget and was handed to the provider (results ok, invalid_output, error, and a model refusal,
which also spends tokens). Blocked rows and pre-send gateway refusals (budget_exceeded,
model_not_priced, ai_not_configured) carry no usage_id and never count.

`call_json` runs the gate chain; a blocked call writes a `result='blocked'` row and raises
`BuilderAiRefused(<block>)` without building a request. Otherwise it binds a TraceContext whose
correlation id is the requirement's (so ai.usage.correlation_id links every reservation to the
requirement even if the caller rolls back its builder.ai_calls row), declares the purpose
(`AiNecessity.user_requested`: a builder call happens only when the deterministic resolver
found no reusable path AND the user asked for AI with `ai_mode=allowed`), and calls the
gateway with a FIXED agent (`builder`), budget (`builder`) and model (BUILDER_AI_MODEL, or the
gateway default). Nothing in `system` or `prompt` can change those.

Accounting: ai.usage (written by the gateway in its own transaction) is the source of truth for
spend. builder.ai_calls rows are written in the caller's session (`flush`, never `commit`) so
they commit or roll back with the builder operation; `usage_for_requirement` reports both and
flags any ai.usage row of the requirement that no ai_calls row links (`unlinked_usage_calls`).
`retry_count` is always NULL (unknown): the Anthropic SDK retries transport errors internally
(AI_MAX_RETRIES) and does not report how many it made.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select

from app.agents.registry import CLAUDE
from app.ai.attribution import ai_usage_for
from app.ai.budget import IST, refusal
from app.ai.gateway import ClaudeGateway, GatewayError
from app.builder.ai_types import (
    AiJson,
    BuilderAiInvalidOutput,
    BuilderAiRefused,
    BuilderPurpose,
    M,
)
from app.builder.contracts import AiBlock, AiMode
from app.builder.settings import BuilderSettings, builder_settings
from app.core.config import Settings
from app.models.ai import Usage
from app.models.builder import AI_PURPOSES, BuilderAiCall, BuilderRequirement
from app.plugins.context import AiCategory, AiNecessity, AiPurpose, TraceContext, ai_purpose, bind

AGENT = "builder"
BUDGET = "builder"
PROVIDER = "anthropic"
NECESSITY = AiNecessity.user_requested
# Gateway codes that mean "refused" (by policy, budget, pricing, key or the model itself);
# every other GatewayError code is recorded as result='error'.
REFUSED_CODES = frozenset(
    {"budget_exceeded", "model_not_priced", "refused", "ai_auth_failed", "ai_not_configured"}
)
# The smallest amount the budget check asks for: `refusal(..., EPS)` is "spend has reached the
# cap" with budget.py's own rules (shared monthly cap, metered budgets, the builder cap).
EPS = Decimal("0.000001")
MAX_PROBLEMS = 20
_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def _now() -> datetime:
    return datetime.now(UTC)


def day_start(now: datetime) -> datetime:
    """The start of `now`'s Asia/Kolkata calendar day, in UTC (the daily-limit window)."""
    local = now.astimezone(IST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


# --- output parsing (the app/ai/assist.py `_json` / `_validate` pattern, with problems) --------


def parse_json_object(text: str) -> tuple[Any, list[str]]:
    """ONE JSON object from the model's text: a code fence is stripped and the object is read
    from the first `{` to the last `}` (as assist._json does). (value, []) or (None, problems)."""
    raw = _FENCE.sub("", text.strip())
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        return None, ["the answer contains no JSON object"]
    try:
        value = json.loads(raw[start : end + 1])
    except ValueError as exc:
        return None, [f"the answer is not valid JSON ({type(exc).__name__})"]
    if not isinstance(value, dict):
        return None, ["the answer is not a JSON object"]
    return value, []


def validation_problems(exc: ValidationError) -> list[str]:
    """Field paths and messages only, never the offending values (they are model output)."""
    out = []
    for e in exc.errors(include_input=False, include_url=False)[:MAX_PROBLEMS]:
        loc = ".".join(str(p) for p in e.get("loc", ())) or "(root)"
        out.append(f"{loc}: {e.get('msg', 'invalid')}"[:300])
    return out


# --- the builder AI -----------------------------------------------------------------------------


class BuilderAi:
    """The builder's AI interface over the app's Claude gateway (see the module docstring)."""

    def __init__(
        self,
        gateway: ClaudeGateway | None,
        *,
        settings: BuilderSettings | None = None,
        core_settings: Settings | None = None,
        paused: Callable[[], bool] = lambda: False,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.gateway = gateway
        self._settings = settings
        self._core = core_settings
        self.paused = paused
        self.clock = clock

    @classmethod
    def from_app_state(cls, state: Any, *, settings: BuilderSettings | None = None) -> BuilderAi:
        """Built from `app.state`: `state.ai` (the gateway, None when the app has none) and the
        admin pause of the `claude` agent that `/api/v1/ai` honours (`state.agent_paused`)."""

        def paused() -> bool:
            flags = getattr(state, "agent_paused", None) or {}
            return bool(flags.get(CLAUDE.id))

        return cls(getattr(state, "ai", None), settings=settings, paused=paused)

    @property
    def settings(self) -> BuilderSettings:
        return self._settings if self._settings is not None else builder_settings()

    @property
    def core(self) -> Settings | None:
        if self._core is not None:
            return self._core
        return self.gateway.settings if self.gateway is not None else None

    def model_requested(self) -> str:
        if self.settings.BUILDER_AI_MODEL:
            return self.settings.BUILDER_AI_MODEL
        core = self.core
        return core.AI_MODEL_MAIN if core is not None else ""

    # --- gates ----------------------------------------------------------------------------

    async def block(self, db: Any, *, user_id: uuid.UUID, ai_mode: AiMode) -> AiBlock | None:
        if AiMode(ai_mode) == AiMode.off:
            return AiBlock.request_ai_off
        bs = self.settings
        if not bs.BUILDER_AI_ENABLED:
            return AiBlock.builder_ai_disabled
        if self.paused():
            return AiBlock.ai_paused
        gw = self.gateway
        if gw is None or not gw.configured:
            return AiBlock.ai_not_configured
        if bs.BUILDER_AI_BUDGET_USD <= 0:
            return AiBlock.budget_exhausted
        if refusal(self.core or gw.settings, await gw.store.spend(), BUDGET, EPS) is not None:
            return AiBlock.budget_exhausted
        if await self.calls_today(db, user_id) >= bs.BUILDER_AI_CALLS_PER_DAY:
            return AiBlock.daily_limit
        return None

    async def calls_today(self, db: Any, user_id: uuid.UUID) -> int:
        """The user's builder calls sent today (rows with a usage_id; see the module doc)."""
        n = await db.scalar(
            select(func.count())
            .select_from(BuilderAiCall)
            .where(BuilderAiCall.owner_user_id == user_id)
            .where(BuilderAiCall.usage_id.is_not(None))
            .where(BuilderAiCall.at >= day_start(self.clock()))
        )
        return int(n or 0)

    # --- the call ---------------------------------------------------------------------------

    async def call_json(
        self,
        db: Any,
        *,
        user_id: uuid.UUID,
        ai_mode: AiMode,
        purpose: BuilderPurpose,
        reason: str,
        model_cls: type[M],
        system: str,
        prompt: str,
        requirement_id: uuid.UUID | None,
        workflow_proposal_id: uuid.UUID | None = None,
        plugin_proposal_id: uuid.UUID | None = None,
        correlation_id: uuid.UUID | None = None,
        attempt: int = 1,
        max_tokens: int | None = None,
    ) -> AiJson:
        if purpose not in AI_PURPOSES:
            raise ValueError(f"unknown builder AI purpose {purpose!r}")
        if correlation_id is None and requirement_id is not None:
            req = await db.get(BuilderRequirement, requirement_id)
            correlation_id = req.correlation_id if req is not None else None
        cid = correlation_id or uuid.uuid4()
        base: dict[str, Any] = {
            "owner_user_id": user_id,
            "requirement_id": requirement_id,
            "workflow_proposal_id": workflow_proposal_id,
            "plugin_proposal_id": plugin_proposal_id,
            "purpose": purpose,
            "reason": (reason or purpose)[:500],
            "attempt": max(0, int(attempt)),
            "retry_count": None,  # unknown: the SDK does not report its transport retries
            "correlation_id": cid,
            "cost_known": False,  # until a response settles it
        }

        blocked = await self.block(db, user_id=user_id, ai_mode=ai_mode)
        if blocked is not None:
            row = await self._record(db, base, result="blocked", error_code=blocked.value)
            raise BuilderAiRefused(blocked.value, f"builder AI blocked: {blocked.value}",
                                   call_id=row.id)  # fmt: skip

        gw = self.gateway
        assert gw is not None  # block() returned None
        bs = self.settings
        model = self.model_requested()
        limit = min(max_tokens or bs.BUILDER_AI_MAX_OUTPUT_TOKENS, bs.BUILDER_AI_MAX_OUTPUT_TOKENS)
        sent = {**base, "provider": PROVIDER, "model_requested": model[:100] or None}
        started = self.clock()
        t0 = time.monotonic()
        try:
            with (
                bind(TraceContext(correlation_id=cid, agent_id=AGENT)),
                ai_purpose(AiPurpose(purpose), NECESSITY, AiCategory.workflow),
            ):
                res = await gw.call(
                    agent=AGENT,
                    budget=BUDGET,
                    system=system,
                    messages=[{"role": "user", "content": prompt}],
                    model=bs.BUILDER_AI_MODEL or None,
                    max_tokens=limit,
                    cache_conversation=False,
                )
        except GatewayError as exc:
            duration = int((time.monotonic() - t0) * 1000)
            usage_id = await self._usage_after_error(db, cid, purpose, started)
            result = "refused" if exc.code in REFUSED_CODES else "error"
            row = await self._record(
                db, sent, result=result, error_code=exc.code, usage_id=usage_id,
                duration_ms=duration,
            )  # fmt: skip
            raise BuilderAiRefused(exc.code, str(exc), call_id=row.id) from None
        duration = int((time.monotonic() - t0) * 1000)

        msg = res.message
        usage = msg.usage
        figures: dict[str, Any] = {
            "usage_id": res.usage_id,
            "model_actual": (getattr(msg, "model", None) or None),
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cost_usd": res.cost_usd,
            "cost_known": True,
            "duration_ms": duration,
        }
        if figures["model_actual"]:
            figures["model_actual"] = figures["model_actual"][:100]
        extra = {
            "cache_read_tokens": usage.cache_read_input_tokens or 0,
            "cache_write_tokens": usage.cache_creation_input_tokens or 0,
            "stop_reason": msg.stop_reason,
            "correlation_id": str(cid),
        }

        data, problems = parse_json_object(res.text)
        value: Any = None
        if not problems:
            try:
                value = model_cls.model_validate(data)
            except ValidationError as exc:
                problems = validation_problems(exc) or ["the answer does not match the schema"]
        if problems:
            code = "invalid_json" if data is None else "schema_invalid"
            row = await self._record(db, sent, result="invalid_output", error_code=code, **figures)
            raise BuilderAiInvalidOutput(
                problems,
                call_id=row.id,
                usage_id=res.usage_id,
                input_tokens=figures["input_tokens"],
                output_tokens=figures["output_tokens"],
                cost_usd=figures["cost_usd"],
            )

        row = await self._record(db, sent, result="ok", **figures)
        return AiJson(
            value=value,
            call_id=row.id,
            usage_id=res.usage_id,
            provider=PROVIDER,
            model_requested=model,
            model_actual=figures["model_actual"],
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=res.cost_usd,
            duration_ms=duration,
            extra=extra,
        )

    # --- rows -----------------------------------------------------------------------------

    async def record_block(
        self,
        db: Any,
        *,
        user_id: uuid.UUID,
        purpose: BuilderPurpose,
        reason: str,
        block: AiBlock,
        requirement_id: uuid.UUID | None,
        workflow_proposal_id: uuid.UUID | None = None,
        plugin_proposal_id: uuid.UUID | None = None,
        correlation_id: uuid.UUID | None = None,
    ) -> int:
        """A needed call that was not made (the caller checked `block()` before building a
        prompt): one `blocked` row, attempt 0, no provider, no tokens."""
        if purpose not in AI_PURPOSES:
            raise ValueError(f"unknown builder AI purpose {purpose!r}")
        if correlation_id is None and requirement_id is not None:
            req = await db.get(BuilderRequirement, requirement_id)
            correlation_id = req.correlation_id if req is not None else None
        row = await self._record(
            db,
            {
                "owner_user_id": user_id,
                "requirement_id": requirement_id,
                "workflow_proposal_id": workflow_proposal_id,
                "plugin_proposal_id": plugin_proposal_id,
                "purpose": purpose,
                "reason": (reason or purpose)[:500],
                "attempt": 0,
                "retry_count": None,
                "correlation_id": correlation_id,
                "cost_known": False,
            },
            result="blocked",
            error_code=AiBlock(block).value,
        )
        return int(row.id)

    @staticmethod
    async def _record(db: Any, fields: dict[str, Any], **more: Any) -> BuilderAiCall:
        values = {**fields, **more}
        if values.get("error_code"):
            values["error_code"] = str(values["error_code"])[:64]
        row = BuilderAiCall(**values)
        db.add(row)
        await db.flush()
        return row

    @staticmethod
    async def _usage_after_error(
        db: Any, cid: uuid.UUID, purpose: str, started: datetime
    ) -> int | None:
        """The ai.usage row the gateway reserved for a call that then failed (its id is not on
        the exception): the newest builder row of this correlation and purpose since the call
        started that no ai_calls row links yet. None when the gateway refused before reserving
        (budget, pricing, key) or the store is not Postgres. Builder calls of one requirement
        run one at a time, so the match is exact in practice; ai.usage stays the truth."""
        linked = select(BuilderAiCall.usage_id).where(BuilderAiCall.usage_id.is_not(None))
        found = await db.scalar(
            select(Usage.id)
            .where(Usage.correlation_id == cid)
            .where(Usage.agent == AGENT)
            .where(Usage.budget == BUDGET)
            .where(Usage.purpose == purpose)
            .where(Usage.at >= started - timedelta(seconds=5))
            .where(Usage.id.not_in(linked))
            .order_by(Usage.id.desc())
            .limit(1)
        )
        return int(found) if found is not None else None


# --- usage reports --------------------------------------------------------------------------


def _money(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


async def usage_for_requirement(
    db: Any, requirement_id: uuid.UUID, *, correlation_id: uuid.UUID | None
) -> dict[str, Any]:
    """What creating this requirement's workflow / plugins cost: builder.ai_calls rows (why, by
    purpose and result) next to ai.usage for the requirement's correlation id (the spend of
    record). Unknown costs are counted, never summed as zero."""
    rows = (
        (
            await db.execute(
                select(BuilderAiCall).where(BuilderAiCall.requirement_id == requirement_id)
            )
        )
        .scalars()
        .all()
    )
    by_purpose: dict[str, int] = {}
    by_result: dict[str, int] = {}
    input_tokens = output_tokens = 0
    cost = Decimal(0)
    unknown = blocked = sent = 0
    for r in rows:
        by_result[r.result] = by_result.get(r.result, 0) + 1
        if r.result == "blocked":
            blocked += 1
            continue
        by_purpose[r.purpose] = by_purpose.get(r.purpose, 0) + 1
        if r.usage_id is not None:
            sent += 1
        input_tokens += r.input_tokens or 0
        output_tokens += r.output_tokens or 0
        if r.cost_known and r.cost_usd is not None:
            cost += r.cost_usd
        elif r.usage_id is not None:
            unknown += 1
    usage = await ai_usage_for(db, correlation_id=correlation_id) if correlation_id else None
    linked = {r.usage_id for r in rows if r.usage_id is not None}
    return {
        "requirement_id": str(requirement_id),
        "correlation_id": str(correlation_id) if correlation_id else None,
        "calls": {
            "total": len(rows),
            "sent": sent,
            "blocked": blocked,
            "by_purpose": by_purpose,
            "by_result": by_result,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": _money(cost),
            "unknown_cost_count": unknown,
        },
        "ai_usage": usage.as_dict() if usage is not None else None,
        # ai.usage rows of this requirement no ai_calls row links (a rolled-back builder write).
        "unlinked_usage_calls": max(0, usage.calls - len(linked)) if usage is not None else 0,
    }


async def execution_usage(db: Any, run_ids: Iterable[uuid.UUID]) -> dict[str, Any]:
    """The recurring cost of running the published workflow: ai.usage per orch run (expected
    0 calls for a deterministic, python-only workflow)."""
    per_run: dict[str, dict[str, Any]] = {}
    calls = unknown = 0
    cost = Decimal(0)
    for rid in dict.fromkeys(run_ids):
        s = await ai_usage_for(db, run_id=rid)
        per_run[str(rid)] = s.as_dict()
        calls += s.calls
        unknown += s.unknown_count
        cost += s.cost_usd
    return {
        "runs": len(per_run),
        "calls": calls,
        "cost_usd": str(cost),
        "unknown_count": unknown,
        "python_only": calls == 0,
        "per_run": per_run,
    }


__all__ = [
    "AGENT",
    "BUDGET",
    "NECESSITY",
    "REFUSED_CODES",
    "BuilderAi",
    "day_start",
    "execution_usage",
    "parse_json_object",
    "usage_for_requirement",
    "validation_problems",
]
