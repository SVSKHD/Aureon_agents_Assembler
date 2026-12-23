"""Trips and the Trip Assistant (docs/50-places.md; contract: the app's docs/places-api.md).
Prefix /api/v1/trips.

Session cookie on every route, CSRF on every write; another account's trip is 404 (admins
included). The trip's `version` guards its stop order: it changes whenever a stop is added,
removed or moved. Calendar events, reminders, notes and tasks live in the app's workspace:
only their ids are stored here.

Trip Assistant: POST /{id}/suggest runs one suggestion run synchronously (app/places/
assistant.py). optimize_order and conflicts are Python only (no gate, no model). Every other
action passes these gates, in order, before anything runs: PLACES_AI_ENABLED (503
places_ai_disabled), the places / claude agent not paused (503 ai_unavailable), consent (403
consent_required), the action's switch (403 action_disabled), PLACES_AI_REQUESTS_PER_MINUTE
(429 rate_limited), a `places` budget above 0 (402 budget_exceeded). Suggestions never change
the trip; /suggestions/{run_id}/accept adds only the picked items.
"""

from __future__ import annotations

import time
import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.agents.registry import CLAUDE, PLACES
from app.ai.budget import month_start
from app.ai.gateway import (
    AuthFailed,
    BudgetRefused,
    ClaudeGateway,
    GatewayError,
    ModelNotPriced,
    NotConfigured,
)
from app.api.ui import ui_module
from app.api.v1.places import limit, providers_for, run
from app.auth.deps import CsrfProtected, Current, DbSession, SettingsDep
from app.core.config import Settings
from app.core.logging import get_logger
from app.models.ai import Usage
from app.models.orch import OrchTask
from app.models.places import ACTIONS, SuggestionRun, Trip, TripStop
from app.places import assistant
from app.places.providers import PlaceData, ProviderError, http_client
from app.places.settings import PlacesSettings, PlacesSettingsDep
from app.schemas import places as s
from app.schemas.common import Page
from app.services import places as svc

UI_MODULE = ui_module("trips", label="Trips", group="personal", icon="map", order=34)
router = APIRouter(prefix="/v1/trips", tags=["trips"])
log = get_logger("api.trips")

ERRORS: dict[int | str, dict[str, Any]] = {404: {}, 409: {}, 422: {}}
AI_ERRORS: dict[int | str, dict[str, Any]] = {
    402: {}, 403: {}, 404: {}, 409: {}, 422: {}, 424: {}, 429: {}, 502: {}, 503: {}, 504: {},
}  # fmt: skip


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message, **extra})


# --- trips ---------------------------------------------------------------------------------------


@router.get("", response_model=Page[s.TripOut])
async def list_trips(
    db: DbSession, current: Current,
    status_: Annotated[s.TripStatus | None, Query(alias="status")] = None,
    limit_: Annotated[int, Query(alias="limit", ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[s.TripOut]:  # fmt: skip
    return await svc.list_trips(db, current.user.id, status_, limit_, offset)


@router.post("", response_model=s.TripOut, status_code=201, responses=ERRORS)
async def create_trip(body: s.TripIn, db: DbSession, current: CsrfProtected) -> s.TripOut:
    return await run(svc.create_trip(db, current.user.id, body))


# --- Trip Assistant preferences (before /{trip_id}) ----------------------------------------------


async def _prefs_out(
    db: DbSession, user_id: uuid.UUID, settings: Settings, ps: PlacesSettings
) -> s.TripAiPreferencesOut:
    row = await svc.ai_preferences(db, user_id)
    spent = await db.scalar(
        select(func.coalesce(func.sum(Usage.cost_usd), 0)).where(
            Usage.budget == "places", Usage.at >= month_start()
        )
    )
    flags = {a: bool((row.actions or {}).get(a)) for a in ACTIONS}
    return s.TripAiPreferencesOut(
        enabled_globally=ps.PLACES_AI_ENABLED,
        consent=bool(row.consent),
        consented_at=row.consented_at,
        actions=s.TripAiActions(**flags),
        model=row.model_tier or "fast",
        models={
            "fast": ps.places_model(settings, "fast") or None,
            "capable": ps.places_model(settings, "capable") or None,
        },
        budget=s.TripAiBudget(
            spent_usd=float(Decimal(spent or 0)),
            limit_usd=float(ps.PLACES_AI_BUDGET_USD),
        ),
    )


@router.get("/ai/preferences", response_model=s.TripAiPreferencesOut)
async def get_ai_preferences(
    db: DbSession, current: Current, settings: SettingsDep, ps: PlacesSettingsDep
) -> s.TripAiPreferencesOut:
    """Whether the Trip Assistant is on for everyone, your consent and per-action switches
    (all off until you turn them on), the model tier, and this month's `places` budget spend
    (all users together) against its cap."""
    return await _prefs_out(db, current.user.id, settings, ps)


@router.put("/ai/preferences", response_model=s.TripAiPreferencesOut, responses={422: {}})
async def put_ai_preferences(
    body: s.TripAiPreferencesIn,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    ps: PlacesSettingsDep,
) -> s.TripAiPreferencesOut:
    """Changes only what is sent. Withdrawing consent stops every AI action at once; the
    switches are kept for when you consent again."""
    await svc.save_ai_preferences(db, current.user.id, body)
    return await _prefs_out(db, current.user.id, settings, ps)


# --- one trip ------------------------------------------------------------------------------------


@router.get("/{trip_id}", response_model=s.TripDetail, responses=ERRORS)
async def get_trip(trip_id: uuid.UUID, db: DbSession, current: Current) -> s.TripDetail:
    """The trip, its stops (by day, unscheduled last; then position), the places they use and
    the deterministic conflicts."""
    return await run(svc.get_trip(db, current.user.id, trip_id))


@router.patch("/{trip_id}", response_model=s.TripDetail, responses=ERRORS)
async def patch_trip(
    trip_id: uuid.UUID, body: s.TripPatch, db: DbSession, current: CsrfProtected
) -> s.TripDetail:
    """Needs `version`. `status: completed` stamps completed_at."""
    return await run(svc.patch_trip(db, current.user.id, trip_id, body))


@router.delete("/{trip_id}", status_code=204, responses=ERRORS)
async def delete_trip(trip_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    """The trip, its stops and its suggestion runs go; the places stay saved."""
    await run(svc.delete_trip(db, current.user.id, trip_id))


@router.post("/{trip_id}/duplicate", response_model=s.TripDetail, status_code=201,
             responses=ERRORS)  # fmt: skip
async def duplicate_trip(
    trip_id: uuid.UUID, body: s.TripDuplicateIn, db: DbSession, current: CsrfProtected
) -> s.TripDetail:
    """Stops are copied. With `start_date`, days shift by the same offset; otherwise every
    stop becomes unscheduled. Workspace links are not copied."""
    return await run(svc.duplicate_trip(db, current.user.id, trip_id, body))


@router.post("/{trip_id}/destinations", response_model=s.StopOut, status_code=201,
             responses=ERRORS)  # fmt: skip
async def add_destination(
    trip_id: uuid.UUID, body: s.StopIn, request: Request, db: DbSession, current: CsrfProtected
) -> s.StopOut:
    """Adds a saved place, or saves a preview (reusing a duplicate you already saved) and
    adds it. `day` and `time` only as sent; the stop goes last on its day."""
    redis = getattr(request.app.state, "redis", None)
    return await run(svc.add_stop(db, redis, current.user.id, trip_id, body))


@router.patch("/{trip_id}/destinations/{stop_id}", response_model=s.StopOut, responses=ERRORS)
async def patch_destination(
    trip_id: uuid.UUID, stop_id: uuid.UUID, body: s.StopPatch, db: DbSession,
    current: CsrfProtected,
) -> s.StopOut:  # fmt: skip
    """Needs the stop's `version`. A new `day` moves it to the end of that day (`null` =
    unscheduled); `null` clears time, duration and the workspace ids."""
    return await run(svc.patch_stop(db, current.user.id, trip_id, stop_id, body))


@router.delete("/{trip_id}/destinations/{stop_id}", status_code=204, responses=ERRORS)
async def delete_destination(
    trip_id: uuid.UUID, stop_id: uuid.UUID, db: DbSession, current: CsrfProtected
) -> None:
    await run(svc.delete_stop(db, current.user.id, trip_id, stop_id))


@router.put("/{trip_id}/schedule", response_model=s.TripDetail, responses=ERRORS)
async def put_schedule(
    trip_id: uuid.UUID, body: s.TripScheduleIn, db: DbSession, current: CsrfProtected
) -> s.TripDetail:
    """Bulk reorder or move; the trip's `version` guards the order (409 stale_version)."""
    return await run(svc.put_schedule(db, current.user.id, trip_id, body))


@router.get("/{trip_id}/route", response_model=s.TripRouteOut, responses=ERRORS)
async def route(
    trip_id: uuid.UUID, request: Request, db: DbSession, current: Current, ps: PlacesSettingsDep,
    day: date | None = None,
) -> s.TripRouteOut:  # fmt: skip
    """Legs between consecutive stops (each day, or `day`), always `estimate: true` with the
    method (haversine; google_routes when PLACES_ROUTES_ENABLED and a key). order_suggestion:
    nearest neighbour + 2-opt, deterministic."""
    async with http_client(ps) as http:
        prov = providers_for(request, ps, http)
        return await run(svc.route(db, current.user.id, trip_id, day, prov, ps))


# --- Trip Assistant runs ------------------------------------------------------------------------


def run_out(
    r: SuggestionRun, photo_urls: dict[str, list[str | None]] | None = None
) -> s.SuggestionRunOut:
    sugg = []
    for item in r.suggestions or []:
        pv = dict(item.get("preview") or {})
        urls = (photo_urls or {}).get(item.get("key", ""), [])
        pv["photos"] = [
            {**svc.photo_ref(ph), "url": urls[i] if i < len(urls) else None}
            for i, ph in enumerate(pv.get("photos") or [])
        ]
        preview = svc.preview_out(PlaceData.from_json(pv), None)
        preview.duplicate_of = uuid.UUID(pv["duplicate_of"]) if pv.get("duplicate_of") else None
        sugg.append(s.Suggestion(
            key=item["key"], verified=bool(item.get("verified")), preview=preview,
            reason=item.get("reason") or "", relevance=item.get("relevance"),
            suggested_day=item.get("suggested_day"),
            suggested_window=item.get("suggested_window"), distance_km=item.get("distance_km"),
            travel_min=item.get("travel_min"), estimate=True,
            accepted_stop_id=item.get("accepted_stop_id"),
        ))  # fmt: skip
    return s.SuggestionRunOut(
        id=r.id, client_id=r.client_id, trip_id=r.trip_id, action=r.action,
        instructions=r.instructions, status=r.status, ai_used=r.ai_used,
        ai_reason=r.ai_reason, ai_required=r.ai_required, model=r.model,
        input_tokens=r.input_tokens, output_tokens=r.output_tokens,
        cost_usd=float(r.cost_usd) if r.cost_usd is not None else None,
        duration_ms=r.duration_ms, error=r.error, correlation_id=r.correlation_id,
        run_id=r.run_id, steps=[s.SuggestionStep.model_validate(x) for x in r.steps or []],
        review=r.review, suggestions=sugg,
        unverified=[s.SuggestionUnverified.model_validate(x) for x in r.unverified or []],
        conflicts=[s.TripConflict.model_validate(c) for c in r.conflicts or []],
        order=[s.SuggestionOrder.model_validate(o) for o in r.order or []],
        created_at=r.created_at, finished_at=r.finished_at,
    )  # fmt: skip


async def _gate(
    request: Request, db: DbSession, user_id: uuid.UUID, settings: Settings, ps: PlacesSettings,
    action: str,
    tier: str,
) -> tuple[ClaudeGateway, str]:  # fmt: skip
    """The gates, in the contract's order, before any provider or model call."""
    if not ps.PLACES_AI_ENABLED:
        raise _err(503, "places_ai_disabled", "the Trip Assistant is turned off on this server")
    paused = getattr(request.app.state, "agent_paused", {}) or {}
    if paused.get(PLACES.id) or paused.get(CLAUDE.id):
        raise _err(503, "ai_unavailable", "the Trip Assistant is paused by an admin")
    prefs = await svc.ai_preferences(db, user_id)
    if not prefs.consent:
        raise _err(403, "consent_required", "consent to sending trip data to the AI first")
    if not (prefs.actions or {}).get(action):
        raise _err(403, "action_disabled", f"turn on {action} in the Trip Assistant settings")
    await limit(request, user_id, ps.PLACES_AI_REQUESTS_PER_MINUTE, 60, "places-ai",
                "Trip Assistant runs a minute")  # fmt: skip
    if ps.PLACES_AI_BUDGET_USD <= 0:
        raise _err(402, "budget_exceeded", "the Trip Assistant budget is 0 (PLACES_AI_BUDGET_USD)")
    gw: ClaudeGateway | None = getattr(request.app.state, "ai", None)
    if gw is None or not gw.configured:
        raise _err(503, "ai_unavailable", "ANTHROPIC_API_KEY is not set")
    model = ps.places_model(settings, tier)
    if not model:
        raise _err(503, "ai_unavailable", "no Trip Assistant model is configured")
    return gw, model


def _gateway_http(exc: GatewayError) -> tuple[int, str]:
    if isinstance(exc, BudgetRefused):
        return 402, "budget_exceeded"
    if isinstance(exc, assistant.InvalidOutput):
        return 502, "invalid_model_output"
    if isinstance(exc, NotConfigured | ModelNotPriced | AuthFailed):
        return 503, "ai_unavailable"
    if exc.code == "rate_limited":
        return 429, "rate_limited"
    if exc.code == "timeout":
        return 504, "ai_unavailable"
    return exc.status if exc.status >= 500 else 502, "ai_unavailable"


async def _existing_run(db: DbSession, user_id: uuid.UUID, client_id: str) -> SuggestionRun | None:
    return await db.scalar(
        select(SuggestionRun).where(
            SuggestionRun.user_id == user_id, SuggestionRun.client_id == client_id
        )
    )


@router.post("/{trip_id}/suggest", response_model=s.SuggestionRunOut, status_code=201,
             responses=AI_ERRORS)  # fmt: skip
async def suggest(
    trip_id: uuid.UUID, body: s.SuggestIn, request: Request, db: DbSession,
    current: CsrfProtected, settings: SettingsDep, ps: PlacesSettingsDep,
) -> s.SuggestionRunOut:  # fmt: skip
    """One synchronous suggestion run (replaying `client_id` answers the stored run). Errors
    after the run started carry `detail.run_id` (the run is recorded as failed)."""
    user_id = current.user.id
    trip: Trip = await run(svc.trip_row(db, user_id, trip_id))
    old = await _existing_run(db, user_id, body.client_id)
    if old is not None:
        if old.trip_id != trip.id:
            raise _err(409, "validation", "client_id was used for another trip")
        return run_out(old)
    if body.action == "custom" and not body.instructions:
        raise _err(422, "validation", "custom needs instructions")
    uses_ai = body.action not in assistant.PYTHON_ONLY
    gateway: ClaudeGateway | None = None
    model: str | None = None
    prefs = await svc.ai_preferences(db, user_id)
    tier = body.model or prefs.model_tier or "fast"
    if uses_ai:
        gateway, model = await _gate(request, db, user_id, settings, ps, body.action, tier)
    r = SuggestionRun(
        user_id=user_id, trip_id=trip.id, client_id=body.client_id, action=body.action,
        instructions=body.instructions, status="running", ai_used=False, ai_required=uses_ai,
        ai_reason=assistant.AI_REASON.get(body.action, assistant.DEFAULT_AI_REASON)
        if uses_ai else assistant.PYTHON_REASON,
        correlation_id=uuid.uuid4(), steps=[], suggestions=[], unverified=[], conflicts=[],
        order=[], usage_ids=[],
        request={"day": body.day.isoformat() if body.day else None, "radius_km": body.radius_km,
                 "model": tier if uses_ai else None},
    )  # fmt: skip
    db.add(r)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        again = await _existing_run(db, user_id, body.client_id)
        if again is None:
            raise
        return run_out(again)
    await db.refresh(r)
    redis = getattr(request.app.state, "redis", None)
    t0 = time.monotonic()
    req = assistant.Request(action=body.action, instructions=body.instructions, day=body.day,
                            radius_km=body.radius_km, model=model)  # fmt: skip
    failure: HTTPException | None = None
    async with http_client(ps) as http:
        prov = providers_for(request, ps, http)
        runner = assistant.Runner(db=db, redis=redis, user_id=user_id, run=r, providers=prov)
        await runner.open_task()
        await db.commit()
        status, error = "succeeded", None
        try:
            await assistant.execute(runner, user_id, trip, req, gateway)
        except assistant.Cancelled:
            status, error = "cancelled", "cancelled"
        except assistant.RunFailed as exc:
            status, error = "failed", exc.code
            failure = _err(exc.status, exc.code, exc.message, run_id=str(r.id))
        except ProviderError as exc:
            status, error = "failed", exc.code
            failure = HTTPException(exc.status, {**exc.detail(), "run_id": str(r.id)})
        except GatewayError as exc:
            code_status, code = _gateway_http(exc)
            status, error = "failed", code
            failure = _err(code_status, code, str(exc), run_id=str(r.id))
        except Exception:
            await db.rollback()
            log.exception("places_suggest_crashed")
            status, error = "failed", "internal_error"
            failure = _err(500, "internal_error", "the run failed", run_id=str(r.id))
            r = await db.get(SuggestionRun, r.id) or r
            runner.run = r
    calls = runner.calls
    r.status, r.error = status, error
    r.ai_used = bool(calls) or runner.unknown_calls > 0
    r.model = model if r.ai_used else None
    # Tokens and cost are null when unknown (no call, or a call without usage), never 0.
    known = bool(calls) and runner.unknown_calls == 0
    r.input_tokens = sum(c.message.usage.input_tokens or 0 for c in calls) if known else None
    r.output_tokens = sum(c.message.usage.output_tokens or 0 for c in calls) if known else None
    r.cost_usd = sum((c.cost_usd for c in calls), Decimal(0)) if known else None
    r.usage_ids = [c.usage_id for c in calls]
    r.duration_ms = int((time.monotonic() - t0) * 1000)
    r.finished_at = svc._now()
    await runner.close_task(status, error)
    await db.commit()
    await db.refresh(r)
    log.info("places_suggest", action=r.action, status=status, ai_used=r.ai_used)  # no content
    await _agent_run(request, r)
    if failure is not None:
        raise failure
    return run_out(r, runner.photo_urls)


async def _agent_run(request: Request, r: SuggestionRun) -> None:
    """Best effort: an agent run for the Agents Assembler, without user id or trip content."""
    registry = getattr(request.app.state, "registry", None)
    if registry is None or not r.ai_required:
        return
    try:
        await registry.record_run(
            PLACES.id, r.action, "succeeded" if r.status == "succeeded" else "failed",
            r.duration_ms, error=r.error,
            details={"action": r.action, "model": r.model, "ai_used": r.ai_used,
                     "usage_ids": list(r.usage_ids or []),
                     "cost_usd": str(r.cost_usd) if r.cost_usd is not None else None},
        )  # fmt: skip
    except Exception as exc:  # the registry never breaks the real work
        log.warning("places_agent_run_not_recorded", error=type(exc).__name__)


class SuggestCancelOut(BaseModel):
    cancel_requested: bool
    run: s.SuggestionRunOut | None


@router.post("/{trip_id}/suggest/{run_ref}/cancel", response_model=SuggestCancelOut,
             status_code=202, responses=ERRORS)  # fmt: skip
async def cancel_suggest(
    trip_id: uuid.UUID, run_ref: Annotated[str, Path(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")],
    request: Request, db: DbSession, current: CsrfProtected,
) -> SuggestCancelOut:  # fmt: skip
    """Asks a running suggestion run to stop between steps (a model call in flight finishes).
    `run_ref` is the run id or the `client_id` sent to /suggest (so a run can be cancelled
    before its id is known)."""
    user_id = current.user.id
    await run(svc.trip_row(db, user_id, trip_id))
    redis = getattr(request.app.state, "redis", None)
    conds = [SuggestionRun.client_id == run_ref]
    try:
        conds.append(SuggestionRun.id == uuid.UUID(run_ref))
    except ValueError:
        pass
    r = await db.scalar(
        select(SuggestionRun).where(
            SuggestionRun.user_id == user_id, SuggestionRun.trip_id == trip_id, or_(*conds)
        )
    )
    if r is not None and r.status != "running":
        return SuggestCancelOut(cancel_requested=False, run=run_out(r))
    refs = {run_ref} | ({str(r.id), r.client_id} if r is not None else set())
    if redis is not None:
        try:
            for ref in refs:
                for key in assistant.cancel_keys(user_id, ref):
                    await redis.set(key, "1", ex=assistant.CANCEL_TTL_S)
        except Exception:
            log.warning("places_cancel_flag_unavailable")
    if r is not None and r.run_id is not None:
        task = await db.get(OrchTask, r.run_id)
        if task is not None and task.owner_user_id == user_id and task.status == "running":
            task.cancel_requested = True
            await db.commit()
    return SuggestCancelOut(cancel_requested=True, run=run_out(r) if r is not None else None)


@router.get("/{trip_id}/suggestions", response_model=Page[s.SuggestionRunOut],
            responses=ERRORS)  # fmt: skip
async def list_suggestions(
    trip_id: uuid.UUID, db: DbSession, current: Current,
    limit_: Annotated[int, Query(alias="limit", ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[s.SuggestionRunOut]:  # fmt: skip
    """Past runs of this trip, newest first."""
    await run(svc.trip_row(db, current.user.id, trip_id))
    where = [SuggestionRun.user_id == current.user.id, SuggestionRun.trip_id == trip_id]
    total = await db.scalar(select(func.count()).select_from(SuggestionRun).where(*where))
    rows = (
        await db.scalars(
            select(SuggestionRun)
            .where(*where)
            .order_by(SuggestionRun.created_at.desc(), SuggestionRun.id)
            .limit(limit_)
            .offset(offset)
        )
    ).all()
    return Page(
        items=[run_out(x) for x in rows], total=int(total or 0), limit=limit_, offset=offset
    )


@router.post("/{trip_id}/suggestions/{run_id}/accept", response_model=s.TripDetail,
             responses=ERRORS)  # fmt: skip
async def accept(
    trip_id: uuid.UUID, run_id: uuid.UUID, body: s.SuggestionAcceptIn, request: Request,
    db: DbSession, current: CsrfProtected,
) -> s.TripDetail:  # fmt: skip
    """Saves the picked suggestions (reusing places you already saved) and adds them as
    stops: only the items sent, `day` and `time` only as sent (a suggested day is never
    applied by itself). Accepting an item twice changes nothing."""
    user_id = current.user.id
    trip: Trip = await run(svc.trip_row(db, user_id, trip_id, lock=True))
    r = await db.scalar(
        select(SuggestionRun)
        .where(SuggestionRun.id == run_id, SuggestionRun.user_id == user_id,
               SuggestionRun.trip_id == trip.id)
        .with_for_update()
    )  # fmt: skip
    if r is None:
        raise _err(404, "not_found", "suggestion run not found")
    if r.status != "succeeded":
        code = "cancelled" if r.status == "cancelled" else "validation"
        raise _err(409, code, f"the run is {r.status}: nothing to accept")
    items = {x["key"]: dict(x) for x in r.suggestions or []}
    unknown = [i.key for i in body.items if i.key not in items]
    if unknown:
        raise _err(422, "validation", f"no suggestion {unknown[0]!r} in this run")
    redis = getattr(request.app.state, "redis", None)
    changed = False
    for item in body.items:
        sug = items[item.key]
        if sug.get("accepted_stop_id"):
            continue
        pv = {k: v for k, v in (sug.get("preview") or {}).items() if k != "duplicate_of"}
        place = await svc.save_or_reuse(db, redis, user_id, PlaceData.from_json(pv),
                                        f"sg:{r.id.hex[:24]}:{item.key}")  # fmt: skip
        stop = TripStop(
            user_id=user_id, client_id=f"sg:{r.id.hex[:24]}:{item.key}:stop", trip_id=trip.id,
            place_id=place.id, day=item.day,
            position=await svc._next_position(db, trip.id, item.day),
            time=svc._parse_clock(item.time), status="planned", note="", version=1,
        )  # fmt: skip
        db.add(stop)
        await db.flush()
        sug["accepted_stop_id"] = str(stop.id)
        changed = True
    if changed:
        r.suggestions = [items[x["key"]] for x in r.suggestions or []]
        svc._bump(trip)
    await db.commit()
    await db.refresh(trip)
    return await svc.trip_detail(db, user_id, trip)


__all__ = ["router"]
