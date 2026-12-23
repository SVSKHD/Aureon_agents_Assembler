"""Fitness (docs/49-fitness.md; contract: the app's docs/fitness-api.md). Prefix /api/v1/fitness.

Exercises (custom), favourites, routines (+ starter templates), programs and their generated
schedule, workouts (sessions) with sets, the workout in progress and its app state, personal
records, statistics, body measurements, change sync, export and delete-all. The Fitness Agent
is in fitness_ai.py.

Session cookie on every route, CSRF on every write. Every row is the caller's own: another
account's id is 404, admins included. Errors are {"detail": {"code", "message", ...}}.
Writes carry a `client_id`; replaying one returns what the first request stored.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse

from app.api.ui import ui_module
from app.auth.deps import CsrfProtected, Current, DbSession, SettingsDep
from app.core.logging import get_logger
from app.fitness.catalogue import catalogue
from app.fitness.templates import TemplateName
from app.schemas import fitness as s
from app.schemas.common import Page
from app.services import audit
from app.services import fitness as svc
from app.services.audit import ClientInfo

UI_MODULE = ui_module("fitness", label="Fitness", group="personal", icon="dumbbell", order=31)
router = APIRouter(prefix="/v1/fitness", tags=["fitness"])
log = get_logger("api.fitness")

Limit = Annotated[int, Query(ge=1, le=500)]
Offset = Annotated[int, Query(ge=0)]
UpdatedSince = Annotated[datetime | None, Query()]
Ref = Annotated[str, Query(pattern=s.REF_PATTERN, max_length=96)]
RefPath = Annotated[str, Path(pattern=s.REF_PATTERN, max_length=96)]
From = Annotated[date | None, Query(alias="from")]
To = Annotated[date | None, Query()]
ERRORS: dict[int | str, dict[str, Any]] = {404: {}, 409: {}, 422: {}}


async def _run[T](work: Awaitable[T]) -> T:
    try:
        return await work
    except svc.FitnessError as exc:
        raise HTTPException(exc.status, exc.detail()) from None


def _aware(value: datetime | None, name: str) -> None:
    if value is not None and value.tzinfo is None:
        raise HTTPException(422, {"code": f"naive_{name}", "message": f"{name} needs a UTC offset"})


async def _hourly_limit(request: Request, user_id: uuid.UUID, per_hour: int, bucket: str) -> None:
    """Fixed hourly window in Redis; fails open when Redis is down (like the AI limits)."""
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        return
    key = f"rl:{bucket}:{user_id}:{int(datetime.now(UTC).timestamp()) // 3600}"
    try:
        n = await redis.incr(key)
        if n == 1:
            await redis.expire(key, 3700)
    except Exception as exc:  # pragma: no cover - Redis outage
        log.warning("fitness_rate_limit_unavailable", error=type(exc).__name__)
        return
    if n > per_hour:
        raise HTTPException(
            429, {"code": "rate_limited", "message": f"at most {per_hour} exports an hour"}
        )


# --- catalogue ----------------------------------------------------------------------------------


@router.get("/catalogue/meta")
async def catalogue_meta(_: Current) -> dict[str, Any]:
    """The bundled exercise catalogue's source and size (the app ships the catalogue itself)."""
    cat = catalogue()
    meta = cat.meta
    return {
        "version": meta.get("commit"),
        "count": len(cat),
        "license": meta.get("license"),
        "source": meta.get("source"),
    }


# --- exercises ----------------------------------------------------------------------------------


@router.get("/exercises", response_model=Page[s.ExerciseOut])
async def list_exercises(
    db: DbSession, current: Current, limit: Limit = 100, offset: Offset = 0,
    updated_since: UpdatedSince = None,
) -> Page[s.ExerciseOut]:  # fmt: skip
    _aware(updated_since, "updated_since")
    return await svc.list_exercises(db, current.user.id, limit, offset, updated_since)


@router.post("/exercises", response_model=s.ExerciseOut, status_code=201, responses=ERRORS)
async def create_exercise(
    body: s.ExerciseIn, db: DbSession, current: CsrfProtected
) -> s.ExerciseOut:
    return await _run(svc.create_exercise(db, current.user.id, body))


@router.get("/exercises/history", response_model=s.Items[s.HistoryEntry])
async def exercise_history(
    ref: Ref, db: DbSession, current: Current, limit: Annotated[int, Query(ge=1, le=20)] = 5
) -> s.Items[s.HistoryEntry]:
    """The last completed workouts with this exercise, newest first (previous-workout view)."""
    return s.Items(items=await svc.exercise_history(db, current.user.id, ref, limit))


@router.get("/exercises/{exercise_id}", response_model=s.ExerciseOut, responses=ERRORS)
async def get_exercise(exercise_id: uuid.UUID, db: DbSession, current: Current) -> s.ExerciseOut:
    return await _run(svc.get_exercise(db, current.user.id, exercise_id))


@router.patch("/exercises/{exercise_id}", response_model=s.ExerciseOut, responses=ERRORS)
async def patch_exercise(
    exercise_id: uuid.UUID, body: s.ExercisePatch, db: DbSession, current: CsrfProtected
) -> s.ExerciseOut:
    return await _run(svc.patch_exercise(db, current.user.id, exercise_id, body))


@router.delete("/exercises/{exercise_id}", status_code=204, responses=ERRORS)
async def delete_exercise(exercise_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    await _run(svc.delete_exercise(db, current.user.id, exercise_id))


# --- favourites ---------------------------------------------------------------------------------


@router.get("/favorites", response_model=s.Items[s.FavoriteOut])
async def list_favorites(db: DbSession, current: Current) -> s.Items[s.FavoriteOut]:
    return s.Items(items=await svc.list_favorites(db, current.user.id))


@router.put("/favorites/{ref}", response_model=s.FavoriteOut, responses=ERRORS)
async def put_favorite(ref: RefPath, db: DbSession, current: CsrfProtected) -> s.FavoriteOut:
    """Idempotent."""
    return await _run(svc.put_favorite(db, current.user.id, ref))


@router.delete("/favorites/{ref}", status_code=204)
async def delete_favorite(ref: RefPath, db: DbSession, current: CsrfProtected) -> None:
    """Idempotent: 204 whether or not it was a favourite."""
    await svc.delete_favorite(db, current.user.id, ref)


# --- routines -----------------------------------------------------------------------------------


@router.get("/routines", response_model=Page[s.RoutineOut])
async def list_routines(
    db: DbSession, current: Current, limit: Limit = 100, offset: Offset = 0,
    updated_since: UpdatedSince = None,
) -> Page[s.RoutineOut]:  # fmt: skip
    _aware(updated_since, "updated_since")
    return await svc.list_routines(db, current.user.id, limit, offset, updated_since)


@router.post("/routines", response_model=s.RoutineOut, status_code=201, responses=ERRORS)
async def create_routine(body: s.RoutineIn, db: DbSession, current: CsrfProtected) -> s.RoutineOut:
    return await _run(svc.create_routine(db, current.user.id, body))


@router.post(
    "/routines/templates/{name}",
    response_model=s.Items[s.RoutineOut],
    status_code=201,
    responses=ERRORS,
)
async def create_templates(
    name: TemplateName,
    db: DbSession,
    current: CsrfProtected,
    body: Annotated[s.TemplateIn | None, Body()] = None,
) -> s.Items[s.RoutineOut]:
    """The starter routines of a split (catalogue exercises only; loads left for you to set).
    With `client_id`, a retry returns the routines the first request made."""
    cid = body.client_id if body else None
    return s.Items(items=await _run(svc.create_templates(db, current.user.id, name, cid)))


@router.get("/routines/{routine_id}", response_model=s.RoutineOut, responses=ERRORS)
async def get_routine(routine_id: uuid.UUID, db: DbSession, current: Current) -> s.RoutineOut:
    return await _run(svc.get_routine(db, current.user.id, routine_id))


@router.patch("/routines/{routine_id}", response_model=s.RoutineOut, responses=ERRORS)
async def patch_routine(
    routine_id: uuid.UUID, body: s.RoutinePatch, db: DbSession, current: CsrfProtected
) -> s.RoutineOut:
    """Needs the `version` you last read: 409 `stale_version` otherwise."""
    return await _run(svc.patch_routine(db, current.user.id, routine_id, body))


@router.delete("/routines/{routine_id}", status_code=204, responses=ERRORS)
async def delete_routine(routine_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    await _run(svc.delete_routine(db, current.user.id, routine_id))


# --- programs -----------------------------------------------------------------------------------


@router.get("/programs", response_model=Page[s.ProgramOut])
async def list_programs(
    db: DbSession, current: Current, limit: Limit = 100, offset: Offset = 0,
    updated_since: UpdatedSince = None,
) -> Page[s.ProgramOut]:  # fmt: skip
    _aware(updated_since, "updated_since")
    return await svc.list_programs(db, current.user.id, limit, offset, updated_since)


@router.post("/programs", response_model=s.ProgramOut, status_code=201, responses=ERRORS)
async def create_program(body: s.ProgramIn, db: DbSession, current: CsrfProtected) -> s.ProgramOut:
    return await _run(svc.create_program(db, current.user.id, body))


@router.get("/programs/{program_id}", response_model=s.ProgramOut, responses=ERRORS)
async def get_program(program_id: uuid.UUID, db: DbSession, current: Current) -> s.ProgramOut:
    return await _run(svc.get_program(db, current.user.id, program_id))


@router.patch("/programs/{program_id}", response_model=s.ProgramOut, responses=ERRORS)
async def patch_program(
    program_id: uuid.UUID, body: s.ProgramPatch, db: DbSession, current: CsrfProtected
) -> s.ProgramOut:
    return await _run(svc.patch_program(db, current.user.id, program_id, body))


@router.delete("/programs/{program_id}", status_code=204, responses=ERRORS)
async def delete_program(program_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    await _run(svc.delete_program(db, current.user.id, program_id))


@router.post(
    "/programs/{program_id}/schedule",
    response_model=s.Items[s.ScheduledOut],
    status_code=201,
    responses=ERRORS,
)
async def generate_schedule(
    program_id: uuid.UUID, body: s.GenerateIn, db: DbSession, current: CsrfProtected
) -> s.Items[s.ScheduledOut]:
    """Plans `weeks` weeks from `from`: a workout on each scheduled weekday (Monday = 0), a rest
    day on every other day. Days that already have something scheduled are skipped."""
    return s.Items(items=await _run(svc.generate_schedule(db, current.user.id, program_id, body)))


# --- the schedule -------------------------------------------------------------------------------


@router.get("/schedule", response_model=s.Items[s.ScheduledOut], responses=ERRORS)
async def list_schedule(
    db: DbSession, current: Current, from_: From = None, to: To = None
) -> s.Items[s.ScheduledOut]:
    """Days `from`..`to` (default: 30 days back to 90 ahead; at most 366 days)."""
    return s.Items(items=await _run(svc.list_schedule(db, current.user.id, from_, to)))


@router.post("/schedule", response_model=s.ScheduledOut, status_code=201, responses=ERRORS)
async def create_scheduled(
    body: s.ScheduledIn, db: DbSession, current: CsrfProtected
) -> s.ScheduledOut:
    return await _run(svc.create_scheduled(db, current.user.id, body))


@router.patch("/schedule/{scheduled_id}", response_model=s.ScheduledOut, responses=ERRORS)
async def patch_scheduled(
    scheduled_id: uuid.UUID, body: s.ScheduledPatch, db: DbSession, current: CsrfProtected
) -> s.ScheduledOut:
    """Also how the app stores the ids of the Calendar / Todo / Reminder entries it wrote."""
    return await _run(svc.patch_scheduled(db, current.user.id, scheduled_id, body))


@router.delete("/schedule/{scheduled_id}", status_code=204, responses=ERRORS)
async def delete_scheduled(scheduled_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    await _run(svc.delete_scheduled(db, current.user.id, scheduled_id))


# --- sessions -----------------------------------------------------------------------------------


@router.get("/sessions", response_model=Page[s.FitnessSessionOut])
async def list_sessions(
    db: DbSession, current: Current, status_: Annotated[s.SessionStatus | None,
    Query(alias="status")] = None, from_: From = None, to: To = None, limit: Limit = 50,
    offset: Offset = 0, updated_since: UpdatedSince = None,
) -> Page[s.FitnessSessionOut]:  # fmt: skip
    """Newest first. `from` / `to` are UTC days of `started_at`."""
    _aware(updated_since, "updated_since")
    return await svc.list_sessions(
        db, current.user.id, status=status_, start=from_, end=to, limit=limit, offset=offset,
        updated_since=updated_since,
    )  # fmt: skip


@router.post("/sessions", response_model=s.FitnessSessionOut, status_code=201, responses=ERRORS)
async def create_session(
    body: s.SessionIn, db: DbSession, current: CsrfProtected
) -> s.FitnessSessionOut:
    """Starts a workout. One at a time: 409 `active_session_exists` with its `session_id`."""
    return await _run(svc.create_session(db, current.user.id, body))


@router.get("/sessions/active", response_model=s.ActiveOut, responses={204: {}})
async def get_active(db: DbSession, current: Current) -> s.ActiveOut | Response:
    """The workout in progress (from any device) with its sets and the app's saved state;
    204 when there is none."""
    found = await svc.get_active(db, current.user.id)
    if found is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return found


@router.put(
    "/sessions/active/state",
    response_model=s.ActiveStateOut,
    responses={404: {}, 409: {}, 413: {}, 422: {}},
)
async def put_active_state(
    body: s.ActiveStateIn, db: DbSession, current: CsrfProtected, settings: SettingsDep
) -> s.ActiveStateOut:
    """Saves the app's free-form workout state (rest timer end, cursor, unsent inputs).
    `version` is the one last seen (0 for none): 409 `stale_version` carries the server copy
    in `detail.server`; 413 `state_too_large` above FITNESS_ACTIVE_STATE_MAX_BYTES."""
    size = len(json.dumps(body.state, separators=(",", ":"), ensure_ascii=False).encode())
    return await _run(
        svc.put_active_state(
            db, current.user.id, body, size, settings.FITNESS_ACTIVE_STATE_MAX_BYTES
        )
    )


@router.get("/sessions/{session_id}", response_model=s.SessionDetail, responses=ERRORS)
async def get_session(session_id: uuid.UUID, db: DbSession, current: Current) -> s.SessionDetail:
    """The workout with its sets and `previous`: the last workout of the same routine, else
    the last workout of each of its exercises."""
    return await _run(svc.get_session(db, current.user.id, session_id))


@router.patch("/sessions/{session_id}", response_model=s.FitnessSessionOut, responses=ERRORS)
async def patch_session(
    session_id: uuid.UUID, body: s.SessionPatch, db: DbSession, current: CsrfProtected
) -> s.FitnessSessionOut:
    """History editing and `action`: pause, resume, complete, abandon. 409 `stale_version`,
    409 `invalid_transition`."""
    return await _run(svc.patch_session(db, current.user.id, session_id, body))


@router.delete("/sessions/{session_id}", status_code=204, responses=ERRORS)
async def delete_session(session_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    await _run(svc.delete_session(db, current.user.id, session_id))


@router.post(
    "/sessions/{session_id}/sets",
    response_model=s.SetOut | s.Items[s.SetOut],
    status_code=201,
    responses=ERRORS,
)
async def add_sets(
    session_id: uuid.UUID, body: s.SetIn | s.SetBatchIn, db: DbSession, current: CsrfProtected
) -> s.SetOut | s.Items[s.SetOut]:
    """One set, or {sets: [...]} (at most 100) → {items}. Idempotent on `client_id`."""
    if isinstance(body, s.SetBatchIn):
        return s.Items(items=await _run(svc.add_sets(db, current.user.id, session_id, body.sets)))
    return (await _run(svc.add_sets(db, current.user.id, session_id, [body])))[0]


@router.patch("/sessions/{session_id}/sets/{set_id}", response_model=s.SetOut, responses=ERRORS)
async def patch_set(
    session_id: uuid.UUID, set_id: int, body: s.SetPatch, db: DbSession, current: CsrfProtected
) -> s.SetOut:
    """Edits a set; also substitution (`exercise_ref` + `substituted_from`)."""
    return await _run(svc.patch_set(db, current.user.id, session_id, set_id, body))


@router.delete("/sessions/{session_id}/sets/{set_id}", status_code=204, responses=ERRORS)
async def delete_set(
    session_id: uuid.UUID, set_id: int, db: DbSession, current: CsrfProtected
) -> None:
    await _run(svc.delete_set(db, current.user.id, session_id, set_id))


# --- records and statistics ---------------------------------------------------------------------


@router.get("/records", response_model=s.Items[s.RecordOut])
async def records(
    db: DbSession, current: Current, ref: Annotated[str | None, Query(pattern=s.REF_PATTERN)] = None
) -> s.Items[s.RecordOut]:
    """Computed every time from completed, non-warm-up sets of workouts that were not deleted
    or abandoned. An estimated one-rep max is never a record."""
    return s.Items(items=await svc.records(db, current.user.id, ref))


@router.get("/stats", response_model=s.FitnessStatsOut, responses={422: {}})
async def stats(
    db: DbSession, current: Current, from_: From = None, to: To = None,
    tz: Annotated[str, Query(max_length=64)] = "UTC",
) -> s.FitnessStatsOut:  # fmt: skip
    """Completed workouts in `from`..`to` (local days in `tz`; default the last 4 weeks). Real
    rows only: no data gives zeros, empty lists and nulls."""
    return await _run(svc.stats(db, current.user.id, from_, to, tz))


# --- body ---------------------------------------------------------------------------------------


@router.get("/body", response_model=Page[s.BodyOut])
async def list_body(
    db: DbSession, current: Current, kind: s.BodyKind | None = None, from_: From = None,
    to: To = None, limit: Limit = 100, offset: Offset = 0, updated_since: UpdatedSince = None,
) -> Page[s.BodyOut]:  # fmt: skip
    _aware(updated_since, "updated_since")
    return await svc.list_body(
        db, current.user.id, kind=kind, start=from_, end=to, limit=limit, offset=offset,
        updated_since=updated_since,
    )  # fmt: skip


@router.post("/body", response_model=s.BodyOut, status_code=201, responses=ERRORS)
async def create_body(body: s.BodyIn, db: DbSession, current: CsrfProtected) -> s.BodyOut:
    return await _run(svc.create_body(db, current.user.id, body))


@router.patch("/body/{metric_id}", response_model=s.BodyOut, responses=ERRORS)
async def patch_body(
    metric_id: int, body: s.BodyPatch, db: DbSession, current: CsrfProtected
) -> s.BodyOut:
    return await _run(svc.patch_body(db, current.user.id, metric_id, body))


@router.delete("/body/{metric_id}", status_code=204, responses=ERRORS)
async def delete_body(metric_id: int, db: DbSession, current: CsrfProtected) -> None:
    await _run(svc.delete_body(db, current.user.id, metric_id))


# --- sync, export, delete-all -------------------------------------------------------------------


@router.get("/changes", response_model=s.FitnessChangesOut, responses={422: {}})
async def changes(
    since: datetime, db: DbSession, current: Current, settings: SettingsDep
) -> s.FitnessChangesOut:
    """Everything that changed after `since`, deletes as `deleted` tombstones (kind `all`
    after a delete-all). Store `cursor` and send it next time; when `truncated`, call again
    at once."""
    _aware(since, "since")
    return await svc.changes(db, current.user.id, since, settings.FITNESS_CHANGES_MAX_ROWS)


@router.get("/export", responses={200: {"content": {"application/json": {}}}, 429: {}})
async def export(
    request: Request, db: DbSession, current: Current, settings: SettingsDep
) -> JSONResponse:
    """Every fitness row of yours and your Fitness Agent accounting, as a JSON download.
    FITNESS_EXPORT_PER_HOUR per hour; audited (counts only)."""
    await _hourly_limit(
        request, current.user.id, settings.FITNESS_EXPORT_PER_HOUR, "fitness-export"
    )
    data = await svc.export(db, current.user.id)
    counts = {k: len(v) for k, v in data["tables"].items()}
    audit.record(db, "fitness_exported", ClientInfo.from_request(request),
                 actor_user_id=current.user.id, details={"rows": counts})  # fmt: skip
    await db.commit()
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": f'attachment; filename="fitness-export-{stamp}.json"',
            "Cache-Control": "no-store",
        },
    )


@router.delete("/data", response_model=s.DeleteDataOut, responses={422: {}})
async def delete_data(
    body: s.DeleteDataIn, request: Request, db: DbSession, current: CsrfProtected
) -> s.DeleteDataOut:
    """Deletes every fitness row of yours. `confirm` must be exactly
    "delete all my fitness data". Audited (counts only)."""
    if body.confirm != s.DELETE_PHRASE:
        raise HTTPException(
            422,
            {"code": "confirmation_required",
             "message": f'send {{"confirm": "{s.DELETE_PHRASE}"}} to delete everything'},
        )  # fmt: skip
    counts = await svc.delete_all(db, current.user.id)
    audit.record(db, "fitness_data_deleted", ClientInfo.from_request(request),
                 actor_user_id=current.user.id, details={"deleted": counts})  # fmt: skip
    await db.commit()
    log.info("fitness_data_deleted", rows=sum(counts.values()))
    return s.DeleteDataOut(deleted=counts)


__all__ = ["router"]
