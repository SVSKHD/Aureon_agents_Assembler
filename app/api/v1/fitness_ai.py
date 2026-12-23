"""The Fitness Agent (docs/49-fitness.md). Prefix /api/v1/fitness/ai.

GET/PUT /ai/preferences        consent and the per-workflow switches (+ global switch, budget)
POST    /ai/{workflow}         program_builder, session_review, weekly_review, substitution,
                               progression, voice_interpret → {result, invocation}
GET     /ai/invocations        the caller's own accounting rows (paged)

Before any model call, in this order: FITNESS_AI_ENABLED (503 `fitness_ai_disabled`), the
person's consent (403 `consent_required`), the workflow's switch (403 `workflow_disabled`), an
admin pause of the fitness or claude agent (503 `ai_paused`), Claude configured (503), the
per-user rate limit (429). Then the budget (402 `budget_exceeded`, in the gateway). Every call
that reached the gateway is recorded in fitness.ai_invocations, linked to its ai.usage row:
workflow, fixed purpose, model, tokens, cost, latency, outcome and data categories, never the
content. Agent runs (readable by every user) carry no user id and no fitness data.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from app.agents.registry import CLAUDE, FITNESS
from app.ai.budget import month_start
from app.ai.gateway import BudgetRefused, ClaudeGateway, GatewayError, Refused
from app.api.ui import ui_module
from app.api.v1.ai import rate_limit
from app.auth.deps import CsrfProtected, Current, DbSession, SettingsDep
from app.core.config import Settings
from app.core.logging import get_logger
from app.fitness import agent
from app.models.ai import Usage
from app.models.fitness import FitnessAiInvocation, FitnessAiPreferences
from app.schemas import fitness as fs
from app.schemas.common import Page
from app.services import fitness as svc

UI_MODULE = ui_module(
    "fitness-agent", label="Fitness Agent", group="personal", icon="sparkles", order=32
)
router = APIRouter(prefix="/v1/fitness/ai", tags=["fitness"])
log = get_logger("api.fitness_ai")
AI_ERRORS: dict[int | str, dict[str, Any]] = {
    402: {}, 403: {}, 404: {}, 409: {}, 422: {}, 429: {}, 502: {}, 503: {}, 504: {},
}  # fmt: skip


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


# --- preferences ----------------------------------------------------------------------------


class WorkflowSwitches(BaseModel):
    program_builder: bool = False
    session_review: bool = False
    weekly_review: bool = False
    substitution: bool = False
    progression: bool = False
    voice_interpret: bool = False


class WorkflowPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program_builder: bool | None = None
    session_review: bool | None = None
    weekly_review: bool | None = None
    substitution: bool | None = None
    progression: bool | None = None
    voice_interpret: bool | None = None


class FitnessAiBudgetOut(BaseModel):
    spent_usd: float
    limit_usd: float


class FitnessAiPreferencesOut(BaseModel):
    enabled_globally: bool
    consent_external_ai: bool
    consented_at: datetime | None
    workflows: WorkflowSwitches
    budget: FitnessAiBudgetOut
    model: str | None


class FitnessAiPreferencesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consent_external_ai: bool | None = None
    workflows: WorkflowPatch | None = None


async def _prefs_out(
    db: DbSession, row: FitnessAiPreferences, settings: Settings
) -> FitnessAiPreferencesOut:
    spent = await db.scalar(
        select(func.coalesce(func.sum(Usage.cost_usd), 0)).where(
            Usage.budget == "fitness", Usage.at >= month_start()
        )
    )
    flags = {w: bool((row.workflows or {}).get(w)) for w in agent.WORKFLOWS}
    return FitnessAiPreferencesOut(
        enabled_globally=settings.FITNESS_AI_ENABLED,
        consent_external_ai=bool(row.consent_external_ai),
        consented_at=row.consented_at,
        workflows=WorkflowSwitches(**flags),
        budget=FitnessAiBudgetOut(
            spent_usd=float(Decimal(spent or 0)),
            limit_usd=float(settings.AI_AGENT_BUDGETS_USD.get("fitness", Decimal(0))),
        ),
        model=settings.fitness_model or None,
    )


@router.get("/preferences", response_model=FitnessAiPreferencesOut)
async def get_preferences(
    db: DbSession, current: Current, settings: SettingsDep
) -> FitnessAiPreferencesOut:
    """Whether the agent is on for everyone, your consent and switches (all off until you turn
    them on), and this month's Fitness Agent spend against its cap (all users together)."""
    return await _prefs_out(db, await svc.ai_preferences(db, current.user.id), settings)


@router.put("/preferences", response_model=FitnessAiPreferencesOut, responses={422: {}})
async def put_preferences(
    body: FitnessAiPreferencesIn, db: DbSession, current: CsrfProtected, settings: SettingsDep
) -> FitnessAiPreferencesOut:
    """Sets consent and/or workflow switches (only the ones sent). Withdrawing consent stops
    every workflow at once; the switches are kept for when you consent again."""
    switches = body.workflows.model_dump(exclude_none=True) if body.workflows else None
    row = await svc.save_ai_preferences(db, current.user.id, body.consent_external_ai, switches)
    log.info("fitness_ai_preferences", consent=row.consent_external_ai)
    return await _prefs_out(db, row, settings)


# --- invocations ------------------------------------------------------------------------------


class InvocationBrief(BaseModel):
    id: int
    workflow: str
    purpose: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


class InvocationOut(InvocationBrief):
    outcome: str
    latency_ms: int
    data_categories: list[str]
    created_at: datetime


def _brief(r: FitnessAiInvocation) -> InvocationBrief:
    return InvocationBrief(
        id=r.id, workflow=r.workflow, purpose=r.purpose, model=r.model,
        input_tokens=r.input_tokens, output_tokens=r.output_tokens, cost_usd=float(r.cost_usd),
    )  # fmt: skip


def _full(r: FitnessAiInvocation) -> InvocationOut:
    return InvocationOut(
        **_brief(r).model_dump(), outcome=r.outcome, latency_ms=r.latency_ms,
        data_categories=list(r.data_categories), created_at=r.created_at,
    )  # fmt: skip


@router.get("/invocations", response_model=Page[InvocationOut])
async def list_invocations(
    db: DbSession, current: Current, limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[InvocationOut]:  # fmt: skip
    """Your own Fitness Agent calls, newest first: purpose, model, tokens, cost, outcome."""
    rows, total = await svc.list_invocations(db, current.user.id, limit, offset)
    return Page(items=[_full(r) for r in rows], total=total, limit=limit, offset=offset)


# --- running a workflow -----------------------------------------------------------------------


async def _gate(
    request: Request, db: DbSession, user_id: uuid.UUID, settings: Settings, workflow: str
) -> tuple[ClaudeGateway, str]:
    if not settings.FITNESS_AI_ENABLED:
        raise _err(503, "fitness_ai_disabled", "the Fitness Agent is turned off on this server")
    prefs = await svc.ai_preferences(db, user_id)
    if not prefs.consent_external_ai:
        raise _err(403, "consent_required", "consent to sending fitness data to the AI first")
    if not (prefs.workflows or {}).get(workflow):
        raise _err(403, "workflow_disabled", f"turn on {workflow} in the Fitness Agent settings")
    paused = getattr(request.app.state, "agent_paused", {}) or {}
    if paused.get(FITNESS.id) or paused.get(CLAUDE.id):
        raise _err(503, "ai_paused", "the Fitness Agent is paused by an admin")
    gw: ClaudeGateway | None = getattr(request.app.state, "ai", None)
    if gw is None or not gw.configured:
        raise _err(503, "ai_not_configured", "ANTHROPIC_API_KEY is not set")
    model = settings.fitness_model
    if not model:
        raise _err(
            503, "fitness_model_not_configured", "FITNESS_AI_MODEL and AI_MODEL_FAST are empty"
        )
    await rate_limit(request, user_id, settings.FITNESS_AI_REQUESTS_PER_MINUTE, "fitness-ai")
    return gw, model


def _outcome(exc: GatewayError) -> str:
    if isinstance(exc, BudgetRefused):
        return "budget"
    if isinstance(exc, agent.InvalidOutput):
        return "invalid_output"
    if isinstance(exc, Refused):
        return "refused"
    return "error"


def _record(
    db: DbSession, user_id: uuid.UUID, workflow: str, model: str, outcome: str,
    call: Any, latency_ms: int, error: str | None,
) -> FitnessAiInvocation:  # fmt: skip
    row = FitnessAiInvocation(
        user_id=user_id, workflow=workflow, purpose=agent.PURPOSE[workflow], model=model,
        outcome=outcome, latency_ms=latency_ms, error=error,
        data_categories=agent.DATA_CATEGORIES[workflow],
    )  # fmt: skip
    if call is not None:
        u = call.message.usage
        row.usage_id = call.usage_id
        row.input_tokens = u.input_tokens or 0
        row.output_tokens = u.output_tokens or 0
        row.cache_read_tokens = u.cache_read_input_tokens or 0
        row.cache_write_tokens = u.cache_creation_input_tokens or 0
        row.cost_usd = call.cost_usd
    db.add(row)
    return row


async def _agent_run(
    request: Request, workflow: str, ok: bool, ms: int, error: str | None, row: Any
) -> None:
    """Best effort: an agent-run row for the Agents Assembler. Runs are readable by every
    signed-in user, so no user id and no fitness content: workflow, model, cost, usage id."""
    registry = getattr(request.app.state, "registry", None)
    if registry is None:
        return
    try:
        await registry.record_run(
            FITNESS.id, workflow, "succeeded" if ok else "failed", ms, error=error,
            details={"workflow": workflow, "model": row.model, "usage_id": row.usage_id,
                     "cost_usd": str(row.cost_usd or 0), "outcome": row.outcome},
        )  # fmt: skip
    except Exception as exc:  # the registry never breaks the agent's real work
        log.warning("fitness_agent_run_not_recorded", error=type(exc).__name__)


Work = Callable[[ClaudeGateway, str], Awaitable[agent.Outcome]]
Prepare = Callable[[], Awaitable[Work]]


async def _invoke(
    request: Request, db: DbSession, user_id: uuid.UUID, settings: Settings, workflow: str,
    prepare: Prepare,
) -> dict[str, Any]:  # fmt: skip
    gw, model = await _gate(request, db, user_id, settings, workflow)
    try:
        work = await prepare()  # builds the context from the caller's rows: no model call yet
    except svc.FitnessError as exc:
        raise HTTPException(exc.status, exc.detail()) from None
    except agent.InputError as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    t0 = time.monotonic()
    try:
        out = await work(gw, model)
    except GatewayError as exc:
        ms = int((time.monotonic() - t0) * 1000)
        row = _record(db, user_id, workflow, model, _outcome(exc), getattr(exc, "call", None),
                      ms, exc.code)  # fmt: skip
        await db.commit()
        await _agent_run(request, workflow, False, ms, exc.code, row)
        log.info("fitness_ai_call", workflow=workflow, outcome=row.outcome)  # never content
        raise _err(exc.status, exc.code, str(exc)) from None
    ms = int((time.monotonic() - t0) * 1000)
    row = _record(db, user_id, workflow, model, "ok", out.call, ms, None)
    await db.commit()
    await db.refresh(row)
    await _agent_run(request, workflow, True, ms, None, row)
    log.info("fitness_ai_call", workflow=workflow, outcome="ok", cost_usd=str(row.cost_usd))
    return {"result": out.result, "invocation": _brief(row)}


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProgramBuilderIn(_In):
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    days_per_week: Annotated[int, Field(ge=2, le=6)]
    equipment: Annotated[list[fs.Equipment], Field(max_length=12)] = []
    experience: fs.Level = "beginner"


class ProgramDraft(BaseModel):
    name: str
    routines: list[dict[str, Any]]
    notes: str


class ProgramBuilderOut(BaseModel):
    result: ProgramDraft
    invocation: InvocationBrief


@router.post("/program_builder", response_model=ProgramBuilderOut, responses=AI_ERRORS)
async def program_builder(
    body: ProgramBuilderIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: SettingsDep,
) -> dict[str, Any]:  # fmt: skip
    """A draft program from catalogue exercises only. Nothing is saved: create the routines
    and the program yourself if you like it."""

    async def prepare() -> Work:
        async def work(gw: ClaudeGateway, model: str) -> agent.Outcome:
            return await agent.program_builder(
                gw, model, goal=body.goal, days_per_week=body.days_per_week,
                equipment=list(body.equipment), experience=body.experience,
            )  # fmt: skip

        return work

    return await _invoke(request, db, current.user.id, settings, "program_builder", prepare)


class SessionReviewIn(_In):
    session_id: uuid.UUID


class SessionReviewResult(BaseModel):
    summary: str
    highlights: list[str]
    next_time: list[str]


class SessionReviewOut(BaseModel):
    result: SessionReviewResult
    invocation: InvocationBrief


@router.post("/session_review", response_model=SessionReviewOut, responses=AI_ERRORS)
async def session_review(
    body: SessionReviewIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: SettingsDep,
) -> dict[str, Any]:  # fmt: skip
    """A short review of one completed workout against the previous one."""

    async def prepare() -> Work:
        ctx = await agent.session_context(db, current.user.id, body.session_id)

        async def work(gw: ClaudeGateway, model: str) -> agent.Outcome:
            return await agent.session_review(gw, model, context=ctx)

        return work

    return await _invoke(request, db, current.user.id, settings, "session_review", prepare)


class WeeklyReviewIn(_In):
    week_start: date
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "UTC"


class WeeklyReviewResult(BaseModel):
    summary: str
    consistency: str
    recovery_notes: list[str]


class WeeklyReviewOut(BaseModel):
    result: WeeklyReviewResult
    invocation: InvocationBrief


@router.post("/weekly_review", response_model=WeeklyReviewOut, responses=AI_ERRORS)
async def weekly_review(
    body: WeeklyReviewIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: SettingsDep,
) -> dict[str, Any]:  # fmt: skip
    """Consistency and recovery notes for the 7 days from `week_start`."""

    async def prepare() -> Work:
        ctx = await agent.weekly_context(db, current.user.id, body.week_start, body.timezone)

        async def work(gw: ClaudeGateway, model: str) -> agent.Outcome:
            return await agent.weekly_review(gw, model, context=ctx)

        return work

    return await _invoke(request, db, current.user.id, settings, "weekly_review", prepare)


class SubstitutionIn(_In):
    exercise_ref: fs.ExerciseRef
    equipment: Annotated[list[fs.Equipment], Field(max_length=12)] = []


class RankedOut(BaseModel):
    exercise_ref: str
    reason: str


class SubstitutionResult(BaseModel):
    ranked: list[RankedOut]


class SubstitutionOut(BaseModel):
    result: SubstitutionResult
    invocation: InvocationBrief


@router.post("/substitution", response_model=SubstitutionOut, responses=AI_ERRORS)
async def substitution(
    body: SubstitutionIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: SettingsDep,
) -> dict[str, Any]:  # fmt: skip
    """Ranks catalogue alternatives the server picked (same primary muscles, your equipment)."""

    async def prepare() -> Work:
        ctx, candidates = await agent.substitution_context(
            db, current.user.id, body.exercise_ref, list(body.equipment)
        )

        async def work(gw: ClaudeGateway, model: str) -> agent.Outcome:
            return await agent.substitution(gw, model, context=ctx, candidates=candidates)

        return work

    return await _invoke(request, db, current.user.id, settings, "substitution", prepare)


class ProgressionIn(_In):
    exercise_ref: fs.ExerciseRef


class ProgressionResult(BaseModel):
    weight_kg: float | None
    reps: int | None
    rationale: str


class ProgressionOut(BaseModel):
    result: ProgressionResult
    invocation: InvocationBrief


@router.post("/progression", response_model=ProgressionOut, responses=AI_ERRORS)
async def progression(
    body: ProgressionIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: SettingsDep,
) -> dict[str, Any]:  # fmt: skip
    """A suggested next target (at most +5 % load over your last top set)."""

    async def prepare() -> Work:
        ctx = await agent.progression_context(db, current.user.id, body.exercise_ref)

        async def work(gw: ClaudeGateway, model: str) -> agent.Outcome:
            return await agent.progression(gw, model, ctx=ctx)

        return work

    return await _invoke(request, db, current.user.id, settings, "progression", prepare)


class VoiceInterpretIn(_In):
    transcript: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                                 max_length=500)]  # fmt: skip
    session_id: uuid.UUID | None = None


class VoiceInterpretResult(BaseModel):
    intent: str
    args: dict[str, Any]


class VoiceInterpretOut(BaseModel):
    result: VoiceInterpretResult
    invocation: InvocationBrief


@router.post("/voice_interpret", response_model=VoiceInterpretOut, responses=AI_ERRORS)
async def voice_interpret(
    body: VoiceInterpretIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
) -> dict[str, Any]:
    """One of the fixed voice intents (or `unknown`) for a command the app could not parse.
    The app applies it; nothing is written here."""

    async def prepare() -> Work:
        ctx = await agent.voice_context(db, current.user.id, body.transcript, body.session_id)

        async def work(gw: ClaudeGateway, model: str) -> agent.Outcome:
            return await agent.voice_interpret(gw, model, context=ctx)

        return work

    return await _invoke(request, db, current.user.id, settings, "voice_interpret", prepare)


__all__ = ["router"]
