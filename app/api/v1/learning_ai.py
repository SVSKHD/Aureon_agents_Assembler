"""The Learning mentor (docs/51-learning.md). Prefix /api/v1/learning.

GET  /ai/status        server switch, the person's switch, model and this month's budget
GET  /ai/invocations   the caller's own accounting rows (paged)
POST /mentor           one mentor turn, streamed as server-sent events

Before any model call, in this order: exam mode (409 `exam_mode`: no help during an
assessment, nothing is sent), LEARNING_AI_ENABLED (503 `learning_ai_disabled`), the person's
"Allow AI assistance" (403 `consent_required`), an admin pause of the learning or claude agent
(503 `ai_paused`), Claude configured (503 `ai_not_configured`), a model (503), the per-user rate
limit (429). The budget (`learning`, LEARNING_AI_BUDGET_USD) is checked by the gateway and
arrives as an `error` event `budget_exceeded`.

Events: `start` {provider, model, reason}, `text` {delta}, `done` {invocation}, `error`
{code, message}. Closing the stream (the learner interrupts) cancels the model call. Every call
that reached the gateway is a learning.ai_invocations row: purpose, reason, concept, mode,
model, tokens, cost, duration, outcome, error code; never the content.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.agents.registry import CLAUDE, LEARNING
from app.ai.agents import BUDGET_OF
from app.ai.budget import month_start
from app.ai.gateway import BudgetRefused, ClaudeGateway, GatewayError, Refused
from app.api.ui import ui_module
from app.api.v1.ai import rate_limit
from app.auth.deps import CsrfProtected, Current, DbSession, SettingsDep
from app.core.config import Settings
from app.core.logging import get_logger
from app.learning import mastery, mentor
from app.learning.settings import LearningSettings, LearningSettingsDep
from app.models.ai import Usage
from app.models.learning import LearningAiInvocation, LearningEvidence
from app.schemas import learning as ls
from app.schemas.common import Page
from app.services import learning as svc

UI_MODULE = ui_module(
    "learning-mentor", label="Learning mentor", group="personal", icon="sparkles", order=36
)
router = APIRouter(prefix="/v1/learning", tags=["learning"])
log = get_logger("api.learning_ai")
PING_SECONDS = 15.0
_RUNNING: set[asyncio.Task[None]] = set()


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


class BudgetOut(BaseModel):
    spent_usd: float
    limit_usd: float


class AiStatusOut(BaseModel):
    enabled_globally: bool
    allowed: bool
    configured: bool
    provider: str | None
    model: str | None
    budget: BudgetOut


class InvocationOut(BaseModel):
    id: uuid.UUID
    purpose: str
    reason: str
    concept: str | None
    mode: str | None
    provider: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    duration_ms: int | None
    outcome: str
    error: str | None
    created_at: datetime


def _inv(r: LearningAiInvocation) -> InvocationOut:
    return InvocationOut(
        id=r.id, purpose=r.purpose, reason=r.reason, concept=r.concept, mode=r.mode,
        provider=r.provider, model=r.model, input_tokens=r.input_tokens,
        output_tokens=r.output_tokens,
        cost_usd=float(r.cost_usd) if r.cost_usd is not None else None,
        duration_ms=r.duration_ms, outcome=r.outcome, error=r.error, created_at=r.created_at,
    )  # fmt: skip


async def _spent(db: DbSession) -> Decimal:
    v = await db.scalar(
        select(func.coalesce(func.sum(Usage.cost_usd), 0)).where(
            Usage.budget == BUDGET_OF["learning"], Usage.at >= month_start()
        )
    )
    return Decimal(v or 0)


@router.get("/ai/status", response_model=AiStatusOut)
async def ai_status(
    request: Request,
    db: DbSession,
    current: Current,
    settings: SettingsDep,
    ls_: LearningSettingsDep,
) -> AiStatusOut:
    """What the app shows before offering the mentor: never a key, never another user."""
    prefs = await svc.get_prefs(db, current.user.id)
    gw = getattr(request.app.state, "ai", None)
    model = ls_.model(settings) or None
    return AiStatusOut(
        enabled_globally=ls_.LEARNING_AI_ENABLED,
        allowed=prefs.ai_enabled,
        configured=bool(gw is not None and gw.configured),
        provider="anthropic" if gw is not None and gw.configured else None,
        model=model,
        budget=BudgetOut(
            spent_usd=float(await _spent(db)), limit_usd=float(ls_.LEARNING_AI_BUDGET_USD)
        ),
    )


@router.get("/ai/invocations", response_model=Page[InvocationOut])
async def invocations(
    db: DbSession,
    current: Current,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[InvocationOut]:
    where = LearningAiInvocation.user_id == current.user.id
    total = await db.scalar(select(func.count()).select_from(LearningAiInvocation).where(where))
    rows = (
        await db.scalars(
            select(LearningAiInvocation)
            .where(where)
            .order_by(LearningAiInvocation.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return Page(items=[_inv(r) for r in rows], total=int(total or 0), limit=limit, offset=offset)


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=8000)


class ContextIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    concept: str | None = Field(default=None, pattern=ls.CONCEPT_PATTERN, max_length=160)
    lesson: str | None = Field(default=None, max_length=8000)
    selected_part: str | None = Field(default=None, max_length=64)
    parts: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")]] = Field(
        default_factory=list, max_length=60
    )
    code: str | None = Field(default=None, max_length=40_000)
    language: str | None = Field(default=None, max_length=32)
    selected_lines: str | None = Field(default=None, max_length=32)
    console: str | None = Field(default=None, max_length=8000)
    test_failures: list[Annotated[str, Field(max_length=1000)]] = Field(
        default_factory=list, max_length=20
    )
    challenge: str | None = Field(default=None, max_length=8000)


class MentorIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    mode: Literal["mentor", "practice", "exam"] = "mentor"
    language: Literal["en", "te"] = "en"
    hint_level: int = Field(default=1, ge=1, le=3)
    context: ContextIn = Field(default_factory=ContextIn)
    history: list[TurnIn] = Field(default_factory=list, max_length=40)
    voice: bool = False


REASON = {
    "mentor": "You asked the mentor to explain",
    "practice": "You asked for a hint while practising",
}


async def _gate(
    request: Request,
    db: DbSession,
    user_id: uuid.UUID,
    settings: Settings,
    lset: LearningSettings,
    mode: str,
) -> tuple[ClaudeGateway, str]:
    if mode == "exam":
        raise _err(
            409, "exam_mode", "no help during an assessment; feedback comes after you submit"
        )
    if not lset.LEARNING_AI_ENABLED:
        raise _err(503, "learning_ai_disabled", "Learning AI is turned off on this server")
    prefs = await svc.get_prefs(db, user_id)
    if not prefs.ai_enabled:
        raise _err(403, "consent_required", "turn on AI assistance in Learning settings first")
    paused = getattr(request.app.state, "agent_paused", {}) or {}
    if paused.get(LEARNING.id) or paused.get(CLAUDE.id):
        raise _err(503, "ai_paused", "the Learning mentor is paused by an admin")
    gw: ClaudeGateway | None = getattr(request.app.state, "ai", None)
    if gw is None or not gw.configured:
        raise _err(503, "ai_not_configured", "ANTHROPIC_API_KEY is not set")
    model = lset.model(settings)
    if not model:
        raise _err(
            503, "learning_model_not_configured", "LEARNING_AI_MODEL and AI_MODEL_FAST are empty"
        )
    await rate_limit(request, user_id, lset.LEARNING_AI_REQUESTS_PER_MINUTE, "learning-ai")
    return gw, model


async def _known(db: DbSession, user_id: uuid.UUID, concept: str | None) -> mentor.Known:
    """The learner's measured level and recent mistakes on this concept (from evidence)."""
    if not concept:
        return mentor.Known()
    rows = (
        await db.scalars(
            select(LearningEvidence)
            .where(LearningEvidence.user_id == user_id, LearningEvidence.concept == concept)
            .order_by(LearningEvidence.created_at.desc())
            .limit(500)
        )
    ).all()
    if not rows:
        return mentor.Known(level="new")
    st = mastery.concept_state(concept, [svc._ev(r) for r in rows], svc._now())
    mistakes: list[str] = []
    for r in rows:
        if r.outcome != "pass" and len(mistakes) < 5:
            note = r.detail.get("mistake") if isinstance(r.detail, dict) else None
            mistakes.append(
                f"{r.activity.replace('_', ' ')} {r.outcome}"
                + (f" ({str(note)[:120]})" if note else "")
            )
    return mentor.Known(
        level=st.level, skills={k: v.value for k, v in st.skills.items()}, mistakes=mistakes
    )


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def _outcome(exc: GatewayError) -> str:
    if isinstance(exc, BudgetRefused):
        return "budget"
    if isinstance(exc, Refused):
        return "refused"
    return "error"


@router.post(
    "/mentor",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}},
        403: {},
        409: {},
        422: {},
        429: {},
        503: {},
    },
)
async def mentor_turn(
    body: MentorIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    lset: LearningSettingsDep,
) -> StreamingResponse:
    user_id = current.user.id
    gw, model = await _gate(request, db, user_id, settings, lset, body.mode)
    ctx = mentor.Context(**body.context.model_dump())
    known = await _known(db, user_id, ctx.concept)
    system = mentor.system_prompt(body.mode, body.language, ctx, known, body.hint_level)
    msgs = mentor.messages([mentor.Turn(t.role, t.text) for t in body.history], body.message, ctx)
    reason = REASON[body.mode] + (" by voice" if body.voice else "")
    maker = request.app.state.sessionmaker
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def on_text(piece: str) -> None:
        await queue.put(("text", {"delta": piece}))

    async def record(outcome: str, ms: int, call: Any, error: str | None) -> InvocationOut:
        async with maker() as s:
            row = LearningAiInvocation(
                user_id=user_id, purpose="mentor" if body.mode == "mentor" else "hint",
                reason=reason,
                concept=ctx.concept, mode=body.mode, provider="anthropic", model=model,
                duration_ms=ms, outcome=outcome, error=error,
            )  # fmt: skip
            if call is not None:
                u = call.message.usage
                row.input_tokens, row.output_tokens = u.input_tokens or 0, u.output_tokens or 0
                row.cost_usd, row.usage_id = call.cost_usd, call.usage_id
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return _inv(row)

    async def work() -> None:
        t0 = time.monotonic()
        await queue.put(("start", {"provider": "anthropic", "model": model, "reason": reason}))
        try:
            call = await gw.call(
                agent="learning:mentor", budget=BUDGET_OF["learning"], system=system, messages=msgs,
                model=model,
                max_tokens=min(lset.LEARNING_MENTOR_MAX_TOKENS, settings.AI_MAX_OUTPUT_TOKENS),
                on_text=on_text,
            )  # fmt: skip
            inv = await record(
                "refused" if call.message.stop_reason == "refusal" else "ok",
                int((time.monotonic() - t0) * 1000),
                call,
                None,
            )
            await queue.put(
                (
                    "done",
                    {
                        "invocation": inv.model_dump(mode="json"),
                        "markers": mentor.markers(call.text),
                    },
                )
            )
            log.info("learning_mentor_call", outcome=inv.outcome, mode=body.mode)  # never content
        except asyncio.CancelledError:
            await asyncio.shield(
                record("error", int((time.monotonic() - t0) * 1000), None, "cancelled")
            )
            log.info("learning_mentor_call", outcome="cancelled", mode=body.mode)
            raise
        except GatewayError as exc:
            await record(
                _outcome(exc),
                int((time.monotonic() - t0) * 1000),
                getattr(exc, "call", None),
                exc.code,
            )
            await queue.put(
                (
                    "error",
                    {
                        "code": "budget_exceeded" if isinstance(exc, BudgetRefused) else exc.code,
                        "message": str(exc),
                    },
                )
            )
        except Exception as exc:
            log.error("learning_mentor_failed", error=type(exc).__name__)
            await queue.put(("error", {"code": "ai_error", "message": "the mentor request failed"}))
        finally:
            await queue.put(None)

    task = asyncio.create_task(work(), name="learning-mentor")
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)

    async def events() -> AsyncIterator[str]:
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), PING_SECONDS)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                if item is None:
                    return
                yield _sse(*item)
        finally:
            if not task.done():  # the learner interrupted: stop the model call
                task.cancel()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


__all__ = ["router"]
