"""Fitness data (docs/49-fitness.md). Every query is scoped to the caller: another account's
row is "not found", exactly like a missing one (admins included).

Errors are FitnessError(status, code, message, extra) and leave the API as
{"detail": {"code", "message", ...extra}}. Writes from the app carry a `client_id`: a replay
with a known client_id returns the row it created the first time and writes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.fitness import stats as st
from app.fitness.catalogue import CAT, CUSTOM, catalogue
from app.fitness.templates import TemplateName, template
from app.models.fitness import (
    ALL_TABLES,
    FitnessActiveState,
    FitnessAiInvocation,
    FitnessAiPreferences,
    FitnessBodyMetric,
    FitnessExercise,
    FitnessFavorite,
    FitnessProgram,
    FitnessRoutine,
    FitnessScheduled,
    FitnessSession,
    FitnessSet,
    FitnessTombstone,
)
from app.schemas import fitness as s
from app.schemas.common import Page

UNFINISHED = ("active", "paused")
MAX_RANGE_DAYS = 366
FUTURE_SLACK = timedelta(minutes=5)


@dataclass(slots=True)
class FitnessError(Exception):
    status: int
    code: str
    message: str
    extra: dict[str, Any] = field(default_factory=dict)

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def _now() -> datetime:
    return datetime.now(UTC)


def _f(v: Decimal | float | None) -> float | None:
    return None if v is None else float(v)


def _dec(v: float | None) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def _not_found(what: str) -> FitnessError:
    return FitnessError(404, "not_found", f"{what} not found")


def _stale(current: int) -> FitnessError:
    return FitnessError(
        409, "stale_version", "changed elsewhere: reload and try again", {"version": current}
    )


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise FitnessError(422, "invalid_timezone", f"unknown timezone {name!r}") from None


def _tomb(db: AsyncSession, user_id: uuid.UUID, kind: str, ref: str) -> None:
    db.add(FitnessTombstone(user_id=user_id, kind=kind, ref=ref))


# --- output -------------------------------------------------------------------------------------


def exercise_out(e: FitnessExercise) -> s.ExerciseOut:
    return s.ExerciseOut(
        id=e.id, ref=f"{CUSTOM}{e.id}", client_id=e.client_id, name=e.name,
        description=e.description, category=e.category, level=e.level, mechanic=e.mechanic,
        force=e.force, equipment=list(e.equipment), primary_muscles=list(e.primary_muscles),
        secondary_muscles=list(e.secondary_muscles), instructions=list(e.instructions),
        based_on=e.based_on, tracking=e.tracking, created_at=e.created_at,
        updated_at=e.updated_at,
    )  # fmt: skip


def routine_out(r: FitnessRoutine) -> s.RoutineOut:
    return s.RoutineOut(
        id=r.id, client_id=r.client_id, name=r.name, notes=r.notes, kind=r.kind,
        items=list(r.items), version=r.version, created_at=r.created_at, updated_at=r.updated_at,
    )  # fmt: skip


def program_out(p: FitnessProgram) -> s.ProgramOut:
    return s.ProgramOut(
        id=p.id, client_id=p.client_id, name=p.name, kind=p.kind, weeks=p.weeks,
        schedule=list(p.schedule), starts_on=p.starts_on, active=p.active,
        rest_policy=dict(p.rest_policy), version=p.version, created_at=p.created_at,
        updated_at=p.updated_at,
    )  # fmt: skip


def scheduled_out(x: FitnessScheduled) -> s.ScheduledOut:
    return s.ScheduledOut(
        id=x.id, client_id=x.client_id, scheduled_on=x.scheduled_on,
        start_time=x.start_time.strftime("%H:%M") if x.start_time else None,
        timezone=x.timezone, routine_id=x.routine_id, program_id=x.program_id, kind=x.kind,
        status=x.status, session_id=x.session_id, calendar_doc_id=x.calendar_doc_id,
        todo_doc_id=x.todo_doc_id, reminder_doc_id=x.reminder_doc_id, created_at=x.created_at,
        updated_at=x.updated_at,
    )  # fmt: skip


def session_out(x: FitnessSession) -> s.FitnessSessionOut:
    return s.FitnessSessionOut(
        id=x.id, client_id=x.client_id, routine_id=x.routine_id, scheduled_id=x.scheduled_id,
        name=x.name, status=x.status, started_at=x.started_at, ended_at=x.ended_at,
        paused_at=x.paused_at, paused_seconds=x.paused_seconds, notes=x.notes,
        version=x.version, created_at=x.created_at, updated_at=x.updated_at,
    )  # fmt: skip


def set_out(x: FitnessSet) -> s.SetOut:
    return s.SetOut(
        id=x.id, session_id=x.session_id, client_id=x.client_id, exercise_ref=x.exercise_ref,
        exercise_name=x.exercise_name, exercise_position=x.exercise_position,
        set_index=x.set_index, set_type=x.set_type, group_key=x.group_key,
        parent_set_id=x.parent_set_id, reps=x.reps, weight_kg=_f(x.weight_kg),
        duration_s=x.duration_s, distance_m=_f(x.distance_m), rpe=_f(x.rpe), rest_s=x.rest_s,
        completed=x.completed, completed_at=x.completed_at, substituted_from=x.substituted_from,
        notes=x.notes, updated_at=x.updated_at,
    )  # fmt: skip


def body_out(b: FitnessBodyMetric) -> s.BodyOut:
    return s.BodyOut(
        id=b.id, client_id=b.client_id, measured_at=b.measured_at, kind=b.kind,
        value=float(b.value), unit=b.unit, source=b.source, note=b.note,
        created_at=b.created_at, updated_at=b.updated_at,
    )  # fmt: skip


# --- exercise refs ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RefInfo:
    name: str
    primary_muscles: tuple[str, ...]
    equipment: tuple[str, ...]
    mechanic: str | None
    force: str | None


def _custom_id(ref: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(ref[len(CUSTOM) :])
    except ValueError:
        return None


async def resolve_refs(
    db: AsyncSession, user_id: uuid.UUID, refs: Iterable[str], *, include_deleted: bool = False
) -> dict[str, RefInfo]:
    """Each ref's name and muscles. An unknown catalogue id or a custom exercise that is not
    the caller's (or is deleted, unless `include_deleted`) is a 422 `unknown_exercise`."""
    wanted = set(refs)
    out: dict[str, RefInfo] = {}
    customs: dict[uuid.UUID, str] = {}
    cat = catalogue()
    for ref in wanted:
        if ref.startswith(CAT):
            e = cat.get(ref)
            if e is None:
                raise FitnessError(422, "unknown_exercise", f"{ref} is not in the catalogue")
            out[ref] = RefInfo(e.name, e.primary_muscles, (e.equipment,), e.mechanic, e.force)
        else:
            cid = _custom_id(ref) if ref.startswith(CUSTOM) else None
            if cid is None:
                raise FitnessError(422, "unknown_exercise", f"{ref} is not an exercise ref")
            customs[cid] = ref
    if customs:
        q = select(FitnessExercise).where(
            FitnessExercise.user_id == user_id, FitnessExercise.id.in_(customs)
        )
        if not include_deleted:
            q = q.where(FitnessExercise.deleted_at.is_(None))
        for row in (await db.scalars(q)).all():
            out[customs[row.id]] = RefInfo(
                row.name, tuple(row.primary_muscles), tuple(row.equipment), row.mechanic, row.force
            )
        missing = [r for r in customs.values() if r not in out]
        if missing:
            raise FitnessError(422, "unknown_exercise", f"{missing[0]} is not your exercise")
    return out


async def muscle_lookup(db: AsyncSession, user_id: uuid.UUID) -> dict[str, tuple[str, ...]]:
    """Primary muscles of the caller's custom exercises (deleted ones too: history)."""
    rows = (
        await db.execute(
            select(FitnessExercise.id, FitnessExercise.primary_muscles).where(
                FitnessExercise.user_id == user_id
            )
        )
    ).all()
    return {f"{CUSTOM}{i}": tuple(m) for i, m in rows}


def muscles_of_ref(ref: str, custom: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    e = catalogue().get(ref)
    if e is not None:
        return e.primary_muscles
    return custom.get(ref, ())


# --- generic helpers -------------------------------------------------------------------------


async def _page[T](
    db: AsyncSession, q: Any, count_q: Any, limit: int, offset: int, conv: Any
) -> Page[Any]:
    total = await db.scalar(count_q)
    rows = (await db.scalars(q.limit(limit).offset(offset))).all()
    return Page(items=[conv(r) for r in rows], total=int(total or 0), limit=limit, offset=offset)


async def _by_client(
    db: AsyncSession, model: Any, user_id: uuid.UUID, client_id: str | None
) -> Any | None:
    if client_id is None:
        return None
    return await db.scalar(
        select(model).where(model.user_id == user_id, model.client_id == client_id)
    )


# --- exercises ----------------------------------------------------------------------------------


async def list_exercises(
    db: AsyncSession, user_id: uuid.UUID, limit: int, offset: int, updated_since: datetime | None
) -> Page[s.ExerciseOut]:
    where = [FitnessExercise.user_id == user_id, FitnessExercise.deleted_at.is_(None)]
    if updated_since is not None:
        where.append(FitnessExercise.updated_at > updated_since)
    q = (
        select(FitnessExercise)
        .where(*where)
        .order_by(FitnessExercise.updated_at.desc(), FitnessExercise.id)
    )
    cq = select(func.count()).select_from(FitnessExercise).where(*where)
    return await _page(db, q, cq, limit, offset, exercise_out)


def _based_on(ref: str | None) -> None:
    if ref is not None and catalogue().get(ref) is None:
        raise FitnessError(422, "unknown_exercise", "based_on must be a catalogue exercise")


async def create_exercise(
    db: AsyncSession, user_id: uuid.UUID, body: s.ExerciseIn
) -> s.ExerciseOut:
    old = await _by_client(db, FitnessExercise, user_id, body.client_id)
    if old is not None:
        return exercise_out(old)
    _based_on(body.based_on)
    e = FitnessExercise(user_id=user_id, **body.model_dump())
    db.add(e)
    await db.commit()
    await db.refresh(e)
    return exercise_out(e)


async def _exercise(
    db: AsyncSession, user_id: uuid.UUID, exercise_id: uuid.UUID, *, lock: bool = False
) -> FitnessExercise:
    q = select(FitnessExercise).where(
        FitnessExercise.id == exercise_id,
        FitnessExercise.user_id == user_id,
        FitnessExercise.deleted_at.is_(None),
    )
    e = await db.scalar(q.with_for_update() if lock else q)
    if e is None:
        raise _not_found("exercise")
    return e


async def get_exercise(db: AsyncSession, user_id: uuid.UUID, eid: uuid.UUID) -> s.ExerciseOut:
    return exercise_out(await _exercise(db, user_id, eid))


async def patch_exercise(
    db: AsyncSession, user_id: uuid.UUID, eid: uuid.UUID, body: s.ExercisePatch
) -> s.ExerciseOut:
    e = await _exercise(db, user_id, eid, lock=True)
    changes = body.model_dump(exclude_unset=True)
    for key in ("name", "category", "level", "tracking", "description", "equipment",
                "primary_muscles", "secondary_muscles", "instructions"):  # fmt: skip
        if key in changes and changes[key] is None:
            raise FitnessError(422, "invalid_value", f"{key} cannot be null")
    _based_on(changes.get("based_on"))
    for k, v in changes.items():
        setattr(e, k, v)
    e.updated_at = _now()
    await db.commit()
    await db.refresh(e)
    return exercise_out(e)


async def delete_exercise(db: AsyncSession, user_id: uuid.UUID, eid: uuid.UUID) -> None:
    """Soft delete: logged sets keep their name; routines keep the ref (shown as deleted)."""
    e = await _exercise(db, user_id, eid, lock=True)
    e.deleted_at = e.updated_at = _now()
    _tomb(db, user_id, "exercise", str(e.id))
    await db.commit()


# --- favorites ----------------------------------------------------------------------------------


async def list_favorites(db: AsyncSession, user_id: uuid.UUID) -> list[s.FavoriteOut]:
    rows = (
        await db.scalars(
            select(FitnessFavorite)
            .where(FitnessFavorite.user_id == user_id)
            .order_by(FitnessFavorite.created_at.desc(), FitnessFavorite.exercise_ref)
        )
    ).all()
    return [s.FavoriteOut(ref=f.exercise_ref, created_at=f.created_at) for f in rows]


async def put_favorite(db: AsyncSession, user_id: uuid.UUID, ref: str) -> s.FavoriteOut:
    await resolve_refs(db, user_id, [ref])
    fav = await db.get(FitnessFavorite, (user_id, ref))
    if fav is None:
        fav = FitnessFavorite(user_id=user_id, exercise_ref=ref)
        db.add(fav)
        try:
            await db.commit()
        except IntegrityError:  # the same PUT twice at once: it exists now
            await db.rollback()
        fav = await db.get(FitnessFavorite, (user_id, ref))
        assert fav is not None
    return s.FavoriteOut(ref=fav.exercise_ref, created_at=fav.created_at)


async def delete_favorite(db: AsyncSession, user_id: uuid.UUID, ref: str) -> None:
    res = await db.execute(
        delete(FitnessFavorite).where(
            FitnessFavorite.user_id == user_id, FitnessFavorite.exercise_ref == ref
        )
    )
    if res.rowcount:  # type: ignore[attr-defined]
        _tomb(db, user_id, "favorite", ref)
    await db.commit()


# --- routines -----------------------------------------------------------------------------------


async def _check_items(
    db: AsyncSession, user_id: uuid.UUID, items: Sequence[s.RoutineItem]
) -> list[dict[str, Any]]:
    await resolve_refs(db, user_id, {i.exercise_ref for i in items})
    return [i.model_dump() for i in sorted(items, key=lambda i: i.position)]


async def list_routines(
    db: AsyncSession, user_id: uuid.UUID, limit: int, offset: int, updated_since: datetime | None
) -> Page[s.RoutineOut]:
    where = [FitnessRoutine.user_id == user_id, FitnessRoutine.deleted_at.is_(None)]
    if updated_since is not None:
        where.append(FitnessRoutine.updated_at > updated_since)
    q = (
        select(FitnessRoutine)
        .where(*where)
        .order_by(FitnessRoutine.updated_at.desc(), FitnessRoutine.id)
    )
    cq = select(func.count()).select_from(FitnessRoutine).where(*where)
    return await _page(db, q, cq, limit, offset, routine_out)


async def create_routine(db: AsyncSession, user_id: uuid.UUID, body: s.RoutineIn) -> s.RoutineOut:
    old = await _by_client(db, FitnessRoutine, user_id, body.client_id)
    if old is not None:
        return routine_out(old)
    items = await _check_items(db, user_id, body.items)
    r = FitnessRoutine(user_id=user_id, client_id=body.client_id, name=body.name,
                       notes=body.notes, kind=body.kind, items=items)  # fmt: skip
    db.add(r)
    await db.commit()
    await db.refresh(r)
    return routine_out(r)


async def _routine(
    db: AsyncSession, user_id: uuid.UUID, rid: uuid.UUID, *, lock: bool = False
) -> FitnessRoutine:
    q = select(FitnessRoutine).where(
        FitnessRoutine.id == rid,
        FitnessRoutine.user_id == user_id,
        FitnessRoutine.deleted_at.is_(None),
    )
    r = await db.scalar(q.with_for_update() if lock else q)
    if r is None:
        raise _not_found("routine")
    return r


async def get_routine(db: AsyncSession, user_id: uuid.UUID, rid: uuid.UUID) -> s.RoutineOut:
    return routine_out(await _routine(db, user_id, rid))


async def patch_routine(
    db: AsyncSession, user_id: uuid.UUID, rid: uuid.UUID, body: s.RoutinePatch
) -> s.RoutineOut:
    r = await _routine(db, user_id, rid, lock=True)
    if r.version != body.version:
        raise _stale(r.version)
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    if any(changes.get(k, "") is None for k in ("name", "notes", "kind", "items")):
        raise FitnessError(422, "invalid_value", "name, notes, kind and items cannot be null")
    if body.items is not None:
        changes["items"] = await _check_items(db, user_id, body.items)
    for k, v in changes.items():
        setattr(r, k, v)
    r.version += 1
    r.updated_at = _now()
    await db.commit()
    await db.refresh(r)
    return routine_out(r)


async def delete_routine(db: AsyncSession, user_id: uuid.UUID, rid: uuid.UUID) -> None:
    """Soft delete: past sessions keep their routine link and name."""
    r = await _routine(db, user_id, rid, lock=True)
    r.deleted_at = r.updated_at = _now()
    _tomb(db, user_id, "routine", str(r.id))
    await db.commit()


async def create_templates(
    db: AsyncSession, user_id: uuid.UUID, name: TemplateName, client_id: str | None
) -> list[s.RoutineOut]:
    out: list[s.RoutineOut] = []
    for t in template(name):
        cid = f"{client_id}:{t['kind']}" if client_id else None
        old = await _by_client(db, FitnessRoutine, user_id, cid)
        if old is not None:
            out.append(routine_out(old))
            continue
        items = await _check_items(db, user_id, [s.RoutineItem(**i) for i in t["items"]])
        r = FitnessRoutine(user_id=user_id, client_id=cid, name=t["name"], kind=t["kind"],
                           items=items)  # fmt: skip
        db.add(r)
        await db.flush()
        await db.refresh(r)
        out.append(routine_out(r))
    await db.commit()
    return out


# --- programs -----------------------------------------------------------------------------------


async def _owned_routines(
    db: AsyncSession, user_id: uuid.UUID, ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, FitnessRoutine]:
    wanted = set(ids)
    if not wanted:
        return {}
    rows = (
        await db.scalars(
            select(FitnessRoutine).where(
                FitnessRoutine.user_id == user_id,
                FitnessRoutine.id.in_(wanted),
                FitnessRoutine.deleted_at.is_(None),
            )
        )
    ).all()
    found = {r.id: r for r in rows}
    if set(found) != wanted:
        raise FitnessError(404, "routine_not_found", "routine not found")
    return found


def rest_policy_violation(
    days: Sequence[tuple[int, set[str]]], min_rest: int | None
) -> tuple[int, int, str] | None:
    """(weekday a, weekday b, muscle) when two workout days that train the same primary muscle
    have fewer than `min_rest` rest days between them (the week repeats), else None."""
    if not min_rest:
        return None
    for i, (wa, ma) in enumerate(days):
        for j, (wb, mb) in enumerate(days):
            if i == j:
                continue
            gap = (wb - wa) % 7 or 7  # days from a to the next b
            shared = ma & mb
            if shared and gap - 1 < min_rest:
                return wa, wb, sorted(shared)[0]
    return None


def routine_muscles(r: FitnessRoutine, custom: dict[str, tuple[str, ...]]) -> set[str]:
    return {
        m
        for item in r.items
        if item.get("set_type") != "warmup"
        for m in muscles_of_ref(item["exercise_ref"], custom)
    }


async def _check_program(
    db: AsyncSession, user_id: uuid.UUID, schedule: list[s.ProgramDay], rest: s.RestPolicy
) -> list[dict[str, Any]]:
    routines = await _owned_routines(
        db, user_id, {d.routine_id for d in schedule if d.routine_id is not None}
    )
    custom = await muscle_lookup(db, user_id)
    days = [
        (d.weekday, routine_muscles(routines[d.routine_id], custom))
        for d in schedule
        if d.routine_id is not None
    ]
    bad = rest_policy_violation(days, rest.min_rest_days_same_muscle)
    if bad is not None:
        raise FitnessError(
            422,
            "rest_policy_violation",
            f"weekdays {bad[0]} and {bad[1]} both train {bad[2]} with fewer than "
            f"{rest.min_rest_days_same_muscle} rest day(s) between them",
        )
    return [{"weekday": d.weekday, "routine_id": str(d.routine_id) if d.routine_id else None}
            for d in schedule]  # fmt: skip


async def list_programs(
    db: AsyncSession, user_id: uuid.UUID, limit: int, offset: int, updated_since: datetime | None
) -> Page[s.ProgramOut]:
    where = [FitnessProgram.user_id == user_id, FitnessProgram.deleted_at.is_(None)]
    if updated_since is not None:
        where.append(FitnessProgram.updated_at > updated_since)
    q = (
        select(FitnessProgram)
        .where(*where)
        .order_by(FitnessProgram.updated_at.desc(), FitnessProgram.id)
    )
    cq = select(func.count()).select_from(FitnessProgram).where(*where)
    return await _page(db, q, cq, limit, offset, program_out)


async def create_program(db: AsyncSession, user_id: uuid.UUID, body: s.ProgramIn) -> s.ProgramOut:
    old = await _by_client(db, FitnessProgram, user_id, body.client_id)
    if old is not None:
        return program_out(old)
    schedule = await _check_program(db, user_id, body.schedule, body.rest_policy)
    p = FitnessProgram(
        user_id=user_id, client_id=body.client_id, name=body.name, kind=body.kind,
        weeks=body.weeks, schedule=schedule, starts_on=body.starts_on, active=body.active,
        rest_policy=body.rest_policy.model_dump(exclude_none=True),
    )  # fmt: skip
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return program_out(p)


async def _program(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, *, lock: bool = False
) -> FitnessProgram:
    q = select(FitnessProgram).where(
        FitnessProgram.id == pid,
        FitnessProgram.user_id == user_id,
        FitnessProgram.deleted_at.is_(None),
    )
    p = await db.scalar(q.with_for_update() if lock else q)
    if p is None:
        raise _not_found("program")
    return p


async def get_program(db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID) -> s.ProgramOut:
    return program_out(await _program(db, user_id, pid))


async def patch_program(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, body: s.ProgramPatch
) -> s.ProgramOut:
    p = await _program(db, user_id, pid, lock=True)
    if p.version != body.version:
        raise _stale(p.version)
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    for key in ("name", "kind", "schedule", "starts_on", "active", "rest_policy"):
        if key in changes and changes[key] is None:
            raise FitnessError(422, "invalid_value", f"{key} cannot be null")
    schedule = body.schedule if body.schedule is not None else [
        s.ProgramDay(weekday=d["weekday"], routine_id=d["routine_id"]) for d in p.schedule
    ]  # fmt: skip
    rest = body.rest_policy if body.rest_policy is not None else s.RestPolicy(**p.rest_policy)
    changes["schedule"] = await _check_program(db, user_id, schedule, rest)
    changes["rest_policy"] = rest.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(p, k, v)
    p.version += 1
    p.updated_at = _now()
    await db.commit()
    await db.refresh(p)
    return program_out(p)


async def delete_program(db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID) -> None:
    p = await _program(db, user_id, pid, lock=True)
    p.deleted_at = p.updated_at = _now()
    _tomb(db, user_id, "program", str(p.id))
    await db.commit()


def _clock(value: str | None) -> time | None:
    return time.fromisoformat(value) if value else None


def plan_days(
    program_schedule: Sequence[dict[str, Any]],
    starts_on: date,
    weeks: int | None,
    start: date,
    n_weeks: int,
) -> list[tuple[date, str | None]]:
    """(day, routine id or None for rest) for every day from `start` for `n_weeks` weeks,
    inside the program's own span. Weekdays not in the schedule are rest days. Monday = 0."""
    by_day = {d["weekday"]: d["routine_id"] for d in program_schedule}
    last = starts_on + timedelta(days=7 * weeks) if weeks else None
    out = []
    for i in range(7 * n_weeks):
        day = start + timedelta(days=i)
        if day < starts_on or (last is not None and day >= last):
            continue
        out.append((day, by_day.get(day.weekday())))
    return out


async def generate_schedule(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, body: s.GenerateIn
) -> list[s.ScheduledOut]:
    """Deterministic: the same program and range always plan the same days. Days that already
    have anything scheduled are skipped (so running it twice adds nothing)."""
    zone(body.timezone)
    p = await _program(db, user_id, pid, lock=True)
    days = plan_days(p.schedule, p.starts_on, p.weeks, body.from_, body.weeks)
    if not days:
        return []
    routine_ids = {uuid.UUID(r) for _, r in days if r}
    try:
        await _owned_routines(db, user_id, routine_ids)
    except FitnessError:
        raise FitnessError(
            409, "routine_not_found", "a routine of this program was deleted: edit the program"
        ) from None
    taken = set(
        (
            await db.scalars(
                select(FitnessScheduled.scheduled_on).where(
                    FitnessScheduled.user_id == user_id,
                    FitnessScheduled.scheduled_on.between(days[0][0], days[-1][0]),
                )
            )
        ).all()
    )
    made = []
    for day, rid in days:
        if day in taken:
            continue
        x = FitnessScheduled(
            user_id=user_id, scheduled_on=day,
            start_time=_clock(body.start_time) if rid else None, timezone=body.timezone,
            routine_id=uuid.UUID(rid) if rid else None, program_id=p.id,
            kind="workout" if rid else "rest", status="planned",
        )  # fmt: skip
        db.add(x)
        made.append(x)
    await db.flush()
    for x in made:
        await db.refresh(x)
    out = [scheduled_out(x) for x in made]
    await db.commit()
    return out


# --- the schedule -------------------------------------------------------------------------------


def _range(start: date | None, end: date | None, default_back: int, default_ahead: int,
           today: date) -> tuple[date, date]:  # fmt: skip
    start = start or today - timedelta(days=default_back)
    end = end or today + timedelta(days=default_ahead)
    if end < start:
        raise FitnessError(422, "invalid_range", "to is before from")
    if (end - start).days > MAX_RANGE_DAYS:
        raise FitnessError(422, "range_too_long", f"at most {MAX_RANGE_DAYS} days")
    return start, end


async def list_schedule(
    db: AsyncSession, user_id: uuid.UUID, start: date | None, end: date | None
) -> list[s.ScheduledOut]:
    start, end = _range(start, end, 30, 90, _now().date())
    rows = (
        await db.scalars(
            select(FitnessScheduled)
            .where(
                FitnessScheduled.user_id == user_id,
                FitnessScheduled.scheduled_on.between(start, end),
            )
            .order_by(
                FitnessScheduled.scheduled_on, FitnessScheduled.start_time, FitnessScheduled.id
            )
        )
    ).all()
    return [scheduled_out(x) for x in rows]


async def _owned_program_ids(db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID) -> None:
    await _program(db, user_id, pid)


async def _check_scheduled_links(db: AsyncSession, user_id: uuid.UUID, v: dict[str, Any]) -> None:
    if v.get("timezone") is not None:
        zone(v["timezone"])
    if v.get("routine_id") is not None:
        await _owned_routines(db, user_id, [v["routine_id"]])
    if v.get("program_id") is not None:
        await _owned_program_ids(db, user_id, v["program_id"])
    if v.get("session_id") is not None:
        await _session(db, user_id, v["session_id"])


async def create_scheduled(
    db: AsyncSession, user_id: uuid.UUID, body: s.ScheduledIn
) -> s.ScheduledOut:
    old = await _by_client(db, FitnessScheduled, user_id, body.client_id)
    if old is not None:
        return scheduled_out(old)
    v = body.model_dump()
    await _check_scheduled_links(db, user_id, v)
    v["start_time"] = _clock(v["start_time"])
    x = FitnessScheduled(user_id=user_id, **v)
    db.add(x)
    await db.commit()
    await db.refresh(x)
    return scheduled_out(x)


async def _scheduled(
    db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, *, lock: bool = False
) -> FitnessScheduled:
    q = select(FitnessScheduled).where(
        FitnessScheduled.id == sid, FitnessScheduled.user_id == user_id
    )
    x = await db.scalar(q.with_for_update() if lock else q)
    if x is None:
        raise _not_found("scheduled workout")
    return x


async def patch_scheduled(
    db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, body: s.ScheduledPatch
) -> s.ScheduledOut:
    x = await _scheduled(db, user_id, sid, lock=True)
    changes = body.model_dump(exclude_unset=True)
    for key in ("scheduled_on", "timezone", "kind", "status"):
        if key in changes and changes[key] is None:
            raise FitnessError(422, "invalid_value", f"{key} cannot be null")
    await _check_scheduled_links(db, user_id, changes)
    if "start_time" in changes:
        changes["start_time"] = _clock(changes["start_time"])
    for k, v in changes.items():
        setattr(x, k, v)
    x.updated_at = _now()
    await db.commit()
    await db.refresh(x)
    return scheduled_out(x)


async def delete_scheduled(db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID) -> None:
    x = await _scheduled(db, user_id, sid, lock=True)
    await db.delete(x)
    _tomb(db, user_id, "scheduled", str(sid))
    await db.commit()


# --- sessions -----------------------------------------------------------------------------------


async def _session(
    db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, *, lock: bool = False
) -> FitnessSession:
    q = select(FitnessSession).where(
        FitnessSession.id == sid,
        FitnessSession.user_id == user_id,
        FitnessSession.deleted_at.is_(None),
    )
    x = await db.scalar(q.with_for_update() if lock else q)
    if x is None:
        raise _not_found("session")
    return x


async def _unfinished(db: AsyncSession, user_id: uuid.UUID) -> FitnessSession | None:
    return await db.scalar(
        select(FitnessSession).where(
            FitnessSession.user_id == user_id,
            FitnessSession.status.in_(UNFINISHED),
            FitnessSession.deleted_at.is_(None),
        )
    )


def _active_exists(sid: uuid.UUID) -> FitnessError:
    return FitnessError(
        409,
        "active_session_exists",
        "finish or abandon the workout in progress first",
        {"session_id": str(sid)},
    )


async def list_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    status: str | None,
    start: date | None,
    end: date | None,
    limit: int,
    offset: int,
    updated_since: datetime | None,
) -> Page[s.FitnessSessionOut]:
    where: list[Any] = [FitnessSession.user_id == user_id, FitnessSession.deleted_at.is_(None)]
    if status is not None:
        where.append(FitnessSession.status == status)
    if start is not None:
        where.append(FitnessSession.started_at >= datetime.combine(start, time(), UTC))
    if end is not None:
        where.append(
            FitnessSession.started_at < datetime.combine(end + timedelta(days=1), time(), UTC)
        )
    if updated_since is not None:
        where.append(FitnessSession.updated_at > updated_since)
    q = (
        select(FitnessSession)
        .where(*where)
        .order_by(FitnessSession.started_at.desc(), FitnessSession.id)
    )
    cq = select(func.count()).select_from(FitnessSession).where(*where)
    return await _page(db, q, cq, limit, offset, session_out)


async def create_session(
    db: AsyncSession, user_id: uuid.UUID, body: s.SessionIn
) -> s.FitnessSessionOut:
    old = await _by_client(db, FitnessSession, user_id, body.client_id)
    if old is not None:
        return session_out(old)
    running = await _unfinished(db, user_id)
    if running is not None:
        raise _active_exists(running.id)
    name = body.name
    if body.routine_id is not None:
        routine = await _routine(db, user_id, body.routine_id)
        name = name or routine.name
    scheduled = None
    if body.scheduled_id is not None:
        scheduled = await _scheduled(db, user_id, body.scheduled_id, lock=True)
    started = body.started_at or _now()
    if started > _now() + FUTURE_SLACK:
        raise FitnessError(422, "invalid_times", "started_at is in the future")
    x = FitnessSession(
        user_id=user_id, client_id=body.client_id, routine_id=body.routine_id,
        scheduled_id=body.scheduled_id, name=name or "Workout", status="active",
        started_at=started,
    )  # fmt: skip
    db.add(x)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        running = await _unfinished(db, user_id)
        again = await _by_client(db, FitnessSession, user_id, body.client_id)
        if again is not None:
            return session_out(again)
        if running is not None:
            raise _active_exists(running.id) from None
        raise FitnessError(409, "conflict", "try again") from None
    if scheduled is not None:
        scheduled.session_id = x.id
        scheduled.updated_at = _now()
    await db.commit()
    await db.refresh(x)
    return session_out(x)


async def _sets_of(db: AsyncSession, session_ids: Sequence[uuid.UUID]) -> list[FitnessSet]:
    if not session_ids:
        return []
    return list(
        (
            await db.scalars(
                select(FitnessSet)
                .where(FitnessSet.session_id.in_(session_ids))
                .order_by(FitnessSet.exercise_position, FitnessSet.set_index, FitnessSet.id)
            )
        ).all()
    )


async def previous_for(
    db: AsyncSession, user_id: uuid.UUID, x: FitnessSession, refs: set[str]
) -> list[s.PreviousOut]:
    """The last completed workout of the same routine; without a routine, the last completed
    workout of each exercise in this one (only those exercises' sets)."""
    base = [
        FitnessSession.user_id == user_id,
        FitnessSession.deleted_at.is_(None),
        FitnessSession.status == "completed",
        FitnessSession.id != x.id,
        FitnessSession.started_at < x.started_at,
    ]
    if x.routine_id is not None:
        prev = await db.scalar(
            select(FitnessSession)
            .where(*base, FitnessSession.routine_id == x.routine_id)
            .order_by(FitnessSession.started_at.desc())
            .limit(1)
        )
        if prev is not None:
            sets = await _sets_of(db, [prev.id])
            return [s.PreviousOut(session_id=prev.id, started_at=prev.started_at,
                                  sets=[set_out(r) for r in sets])]  # fmt: skip
    if not refs:
        return []
    latest = (
        select(
            FitnessSet.exercise_ref,
            FitnessSession.id,
            FitnessSession.started_at,
            func.row_number()
            .over(partition_by=FitnessSet.exercise_ref, order_by=FitnessSession.started_at.desc())
            .label("n"),
        )
        .join(FitnessSession, FitnessSession.id == FitnessSet.session_id)
        .where(*base, FitnessSet.user_id == user_id, FitnessSet.exercise_ref.in_(refs))
        .subquery()
    )
    rows = (
        await db.execute(
            select(latest.c.exercise_ref, latest.c.id, latest.c.started_at).where(latest.c.n == 1)
        )
    ).all()
    per_session: dict[uuid.UUID, tuple[datetime, set[str]]] = {}
    for ref, sid, started in rows:
        per_session.setdefault(sid, (started, set()))[1].add(ref)
    chosen = sorted(per_session.items(), key=lambda kv: kv[1][0], reverse=True)[:10]
    sets = await _sets_of(db, [sid for sid, _ in chosen])
    out = []
    for sid, (started, wanted) in chosen:
        mine = [set_out(r) for r in sets if r.session_id == sid and r.exercise_ref in wanted]
        out.append(s.PreviousOut(session_id=sid, started_at=started, sets=mine))
    return out


async def get_session(db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID) -> s.SessionDetail:
    x = await _session(db, user_id, sid)
    sets = await _sets_of(db, [x.id])
    refs = {r.exercise_ref for r in sets}
    if not refs and x.routine_id is not None:
        r = await db.get(FitnessRoutine, x.routine_id)
        refs = {i["exercise_ref"] for i in (r.items if r else [])}
    previous = await previous_for(db, user_id, x, refs)
    return s.SessionDetail(
        **session_out(x).model_dump(), sets=[set_out(r) for r in sets], previous=previous
    )


TRANSITIONS: dict[str, dict[str, str]] = {
    "pause": {"active": "paused"},
    "resume": {"paused": "active"},
    "complete": {"active": "completed", "paused": "completed"},
    "abandon": {"active": "abandoned", "paused": "abandoned"},
}


def apply_action(x: FitnessSession, action: str, now: datetime) -> None:
    """The state machine, with pause accounting: time spent paused is added to
    `paused_seconds` on resume, complete or abandon."""
    target = TRANSITIONS[action].get(x.status)
    if target is None:
        raise FitnessError(
            409, "invalid_transition", f"cannot {action} a session that is {x.status}",
            {"status": x.status},
        )  # fmt: skip
    if x.status == "paused" and x.paused_at is not None:
        x.paused_seconds += max(int((now - x.paused_at).total_seconds()), 0)
        x.paused_at = None
    if target == "paused":
        x.paused_at = now
    if target in ("completed", "abandoned"):
        x.ended_at = max(now, x.started_at)
    x.status = target


async def patch_session(
    db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, body: s.SessionPatch
) -> s.FitnessSessionOut:
    x = await _session(db, user_id, sid, lock=True)
    if x.version != body.version:
        raise _stale(x.version)
    now = _now()
    fields = body.model_fields_set
    if "name" in fields:
        if body.name is None:
            raise FitnessError(422, "invalid_value", "name cannot be null")
        x.name = body.name
    if "notes" in fields:
        x.notes = body.notes or ""
    if body.action is not None:
        apply_action(x, body.action, now)
        if x.status in ("completed", "abandoned"):
            await db.execute(
                delete(FitnessActiveState).where(FitnessActiveState.user_id == user_id)
            )
            if x.status == "completed" and x.scheduled_id is not None:
                await db.execute(
                    update(FitnessScheduled)
                    .where(FitnessScheduled.id == x.scheduled_id,
                           FitnessScheduled.user_id == user_id)
                    .values(status="done", session_id=x.id, updated_at=now)
                )  # fmt: skip
    if "started_at" in fields and body.started_at is not None:
        x.started_at = body.started_at
    if "ended_at" in fields and body.ended_at is not None:
        if x.status in UNFINISHED:
            raise FitnessError(422, "not_finished", "ended_at is set when the workout ends")
        x.ended_at = body.ended_at
    if x.started_at > now + FUTURE_SLACK or (x.ended_at is not None and x.ended_at < x.started_at):
        raise FitnessError(422, "invalid_times", "the workout must end after it starts")
    if x.ended_at is not None:
        span = (x.ended_at - x.started_at).total_seconds()
        x.paused_seconds = min(x.paused_seconds, int(span))
    x.version += 1
    x.updated_at = now
    await db.commit()
    await db.refresh(x)
    return session_out(x)


async def delete_session(db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID) -> None:
    """Removed from history (soft delete + tombstone): records and stats stop counting it."""
    x = await _session(db, user_id, sid, lock=True)
    x.deleted_at = x.updated_at = _now()
    await db.execute(
        delete(FitnessActiveState).where(
            FitnessActiveState.user_id == user_id, FitnessActiveState.session_id == sid
        )
    )
    _tomb(db, user_id, "session", str(sid))
    await db.commit()


# --- sets ---------------------------------------------------------------------------------------


async def add_sets(
    db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, sets: Sequence[s.SetIn]
) -> list[s.SetOut]:
    """Idempotent on client_id: a replayed set comes back as it is stored."""
    x = await _session(db, user_id, sid, lock=True)
    existing = {
        r.client_id: r
        for r in (
            await db.scalars(
                select(FitnessSet).where(
                    FitnessSet.session_id == x.id,
                    FitnessSet.client_id.in_([i.client_id for i in sets]),
                )
            )
        ).all()
    }
    new = [i for i in sets if i.client_id not in existing]
    refs = await resolve_refs(db, user_id, {i.exercise_ref for i in new})
    subs = {i.substituted_from for i in new if i.substituted_from}
    if subs:
        await resolve_refs(db, user_id, subs, include_deleted=True)
    parents = {i.parent_set_id for i in new if i.parent_set_id is not None}
    if parents:
        found = set(
            (
                await db.scalars(
                    select(FitnessSet.id).where(
                        FitnessSet.session_id == x.id, FitnessSet.id.in_(parents)
                    )
                )
            ).all()
        )
        if found != parents:
            raise FitnessError(422, "unknown_parent_set", "parent_set_id is not in this session")
    now = _now()
    made: dict[str, FitnessSet] = {}
    for i in new:
        v = i.model_dump()
        v["exercise_name"] = v["exercise_name"] or refs[i.exercise_ref].name
        for k in ("weight_kg", "distance_m", "rpe"):
            v[k] = _dec(v[k])
        if v["completed"] and v["completed_at"] is None:
            v["completed_at"] = now
        row = FitnessSet(session_id=x.id, user_id=user_id, updated_at=now, **v)
        db.add(row)
        made[i.client_id] = row
    await db.flush()
    for row in made.values():
        await db.refresh(row)
    out = [set_out(existing.get(i.client_id) or made[i.client_id]) for i in sets]
    await db.commit()
    return out


async def _set(db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, set_id: int) -> FitnessSet:
    await _session(db, user_id, sid, lock=True)
    row = await db.scalar(
        select(FitnessSet)
        .where(FitnessSet.id == set_id, FitnessSet.session_id == sid, FitnessSet.user_id == user_id)
        .with_for_update()
    )
    if row is None:
        raise _not_found("set")
    return row


async def patch_set(
    db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, set_id: int, body: s.SetPatch
) -> s.SetOut:
    """Edits a logged set; also substitution: a new exercise_ref (+ substituted_from)."""
    row = await _set(db, user_id, sid, set_id)
    changes = body.model_dump(exclude_unset=True)
    for key in ("exercise_ref", "exercise_name", "exercise_position", "set_index", "set_type",
                "completed", "notes"):  # fmt: skip
        if key in changes and changes[key] is None:
            raise FitnessError(422, "invalid_value", f"{key} cannot be null")
    if "exercise_ref" in changes and changes["exercise_ref"] != row.exercise_ref:
        info = (await resolve_refs(db, user_id, [changes["exercise_ref"]]))[changes["exercise_ref"]]
        changes.setdefault("exercise_name", info.name)
    if changes.get("substituted_from"):
        await resolve_refs(db, user_id, [changes["substituted_from"]], include_deleted=True)
    if changes.get("parent_set_id") is not None:
        ok = await db.scalar(
            select(FitnessSet.id).where(
                FitnessSet.id == changes["parent_set_id"], FitnessSet.session_id == sid,
                FitnessSet.id != set_id,
            )
        )  # fmt: skip
        if ok is None:
            raise FitnessError(422, "unknown_parent_set", "parent_set_id is not in this session")
    for k in ("weight_kg", "distance_m", "rpe"):
        if k in changes:
            changes[k] = _dec(changes[k])
    now = _now()
    if changes.get("completed") is True and "completed_at" not in changes and not row.completed:
        changes["completed_at"] = now
    if changes.get("completed") is False and "completed_at" not in changes:
        changes["completed_at"] = None
    for k, v in changes.items():
        setattr(row, k, v)
    row.updated_at = now
    await db.commit()
    await db.refresh(row)
    return set_out(row)


async def delete_set(db: AsyncSession, user_id: uuid.UUID, sid: uuid.UUID, set_id: int) -> None:
    row = await _set(db, user_id, sid, set_id)
    await db.delete(row)
    _tomb(db, user_id, "set", str(set_id))
    await db.commit()


# --- the workout in progress ------------------------------------------------------------------


async def get_active(db: AsyncSession, user_id: uuid.UUID) -> s.ActiveOut | None:
    x = await _unfinished(db, user_id)
    if x is None:
        return None
    sets = await _sets_of(db, [x.id])
    state = await db.get(FitnessActiveState, user_id)
    own = state is not None and state.session_id == x.id
    return s.ActiveOut(
        session=session_out(x), sets=[set_out(r) for r in sets],
        state=dict(state.state) if own and state else None,
        state_version=state.version if own and state else 0,
    )  # fmt: skip


def _state_out(row: FitnessActiveState) -> s.ActiveStateOut:
    return s.ActiveStateOut(session_id=row.session_id, state=dict(row.state), version=row.version,
                            device_id=row.device_id, updated_at=row.updated_at)  # fmt: skip


async def put_active_state(
    db: AsyncSession, user_id: uuid.UUID, body: s.ActiveStateIn, size: int, max_bytes: int
) -> s.ActiveStateOut:
    """Optimistic: `version` must be the one the device last saw (0 when there is none yet).
    A stale write is refused with the server's copy, so the device can merge."""
    if size > max_bytes:
        raise FitnessError(
            413, "state_too_large", f"the workout state is at most {max_bytes} bytes",
            {"max_bytes": max_bytes},
        )  # fmt: skip
    x = await _session(db, user_id, body.session_id)
    if x.status not in UNFINISHED:
        raise FitnessError(409, "session_not_active", "this workout is not in progress")
    row = await db.scalar(
        select(FitnessActiveState).where(FitnessActiveState.user_id == user_id).with_for_update()
    )
    now = _now()
    if row is not None and row.session_id == x.id:
        if row.version != body.version:
            raise FitnessError(
                409, "stale_version", "the workout state changed on another device",
                {"server": _state_out(row).model_dump(mode="json")},
            )  # fmt: skip
        row.state, row.device_id, row.updated_at = body.state, body.device_id, now
        row.version += 1
    else:
        if body.version != 0:
            raise FitnessError(409, "stale_version", "no saved state for this workout yet",
                               {"server": None})  # fmt: skip
        if row is not None:  # left over from an older workout
            await db.delete(row)
            await db.flush()
        row = FitnessActiveState(user_id=user_id, session_id=x.id, state=body.state,
                                 device_id=body.device_id, version=1, updated_at=now)  # fmt: skip
        db.add(row)
    try:
        await db.commit()
    except IntegrityError:  # another device created it at the same moment
        await db.rollback()
        cur = await db.get(FitnessActiveState, user_id)
        raise FitnessError(
            409, "stale_version", "the workout state changed on another device",
            {"server": _state_out(cur).model_dump(mode="json") if cur else None},
        ) from None  # fmt: skip
    await db.refresh(row)
    return _state_out(row)


# --- history, records, stats --------------------------------------------------------------------


def _counting_sessions() -> list[Any]:
    return [FitnessSession.deleted_at.is_(None), FitnessSession.status != "abandoned"]


def _set_row(r: FitnessSet, started: datetime) -> st.SetRow:
    return st.SetRow(
        id=r.id, session_id=r.session_id, exercise_ref=r.exercise_ref,
        exercise_name=r.exercise_name, set_type=r.set_type, completed=r.completed, reps=r.reps,
        weight_kg=_f(r.weight_kg), duration_s=r.duration_s, completed_at=r.completed_at,
        session_started_at=started,
    )  # fmt: skip


async def exercise_history(
    db: AsyncSession, user_id: uuid.UUID, ref: str, limit: int
) -> list[s.HistoryEntry]:
    """The last `limit` completed workouts with this exercise, newest first: every set of it."""
    sessions = (
        await db.execute(
            select(FitnessSession.id, FitnessSession.started_at)
            .where(
                FitnessSession.user_id == user_id,
                FitnessSession.deleted_at.is_(None),
                FitnessSession.status == "completed",
                FitnessSession.id.in_(
                    select(FitnessSet.session_id).where(
                        FitnessSet.user_id == user_id, FitnessSet.exercise_ref == ref
                    )
                ),
            )
            .order_by(FitnessSession.started_at.desc())
            .limit(limit)
        )
    ).all()
    sets = await _sets_of(db, [sid for sid, _ in sessions])
    return [
        s.HistoryEntry(
            session_id=sid,
            started_at=started,
            sets=[set_out(r) for r in sets if r.session_id == sid and r.exercise_ref == ref],
        )
        for sid, started in sessions
    ]


async def counted_sets(
    db: AsyncSession, user_id: uuid.UUID, ref: str | None = None
) -> list[st.SetRow]:
    """Completed, non-warm-up sets of workouts that count (not deleted, not abandoned)."""
    q = (
        select(FitnessSet, FitnessSession.started_at)
        .join(FitnessSession, FitnessSession.id == FitnessSet.session_id)
        .where(
            FitnessSet.user_id == user_id,
            FitnessSet.completed.is_(True),
            FitnessSet.set_type != "warmup",
            *_counting_sessions(),
        )
    )
    if ref is not None:
        q = q.where(FitnessSet.exercise_ref == ref)
    return [_set_row(r, started) for r, started in (await db.execute(q)).all()]


async def records(db: AsyncSession, user_id: uuid.UUID, ref: str | None) -> list[s.RecordOut]:
    rows = await counted_sets(db, user_id, ref)
    return [s.RecordOut(**asdict(r)) for r in st.personal_records(rows)]


async def stats(
    db: AsyncSession, user_id: uuid.UUID, start: date | None, end: date | None, tz_name: str
) -> s.FitnessStatsOut:
    tz = zone(tz_name)
    today = _now().astimezone(tz).date()
    end = end or today
    start = start or end - timedelta(days=27)
    start, end = _range(start, end, 0, 0, today)
    lo = datetime.combine(start, time(), tz)
    hi = datetime.combine(end + timedelta(days=1), time(), tz)
    sess = (
        await db.scalars(
            select(FitnessSession).where(
                FitnessSession.user_id == user_id,
                FitnessSession.deleted_at.is_(None),
                FitnessSession.status == "completed",
                FitnessSession.started_at >= lo,
                FitnessSession.started_at < hi,
            )
        )
    ).all()
    srows = [st.SessionRow(x.id, x.started_at, x.ended_at, x.paused_seconds) for x in sess]
    started = {x.id: x.started_at for x in sess}
    set_rows = [_set_row(r, started[r.session_id]) for r in await _sets_of(db, list(started))]
    sched = (
        await db.execute(
            select(
                FitnessScheduled.scheduled_on, FitnessScheduled.kind, FitnessScheduled.status
            ).where(
                FitnessScheduled.user_id == user_id,
                FitnessScheduled.scheduled_on.between(start, end),
            )
        )
    ).all()
    last = await db.scalar(
        select(func.max(func.coalesce(FitnessSession.ended_at, FitnessSession.started_at))).where(
            FitnessSession.user_id == user_id,
            FitnessSession.deleted_at.is_(None),
            FitnessSession.status == "completed",
        )
    )
    custom = await muscle_lookup(db, user_id)
    data = st.stats(
        sessions=srows, sets=set_rows,
        scheduled=[st.ScheduledRow(d, k, x) for d, k, x in sched], start=start, end=end, tz=tz,
        muscles_of=lambda ref: muscles_of_ref(ref, custom), last_workout_at=last,
    )  # fmt: skip
    return s.FitnessStatsOut.model_validate(data)


# --- body metrics -------------------------------------------------------------------------------

UNITS = {"bodyweight": ("kg", "lb"), "body_fat_pct": ("pct",)}


def _check_unit(kind: str, unit: str) -> None:
    allowed = UNITS.get(kind, ("cm", "in"))
    if unit not in allowed:
        raise FitnessError(422, "invalid_unit", f"{kind} is measured in {' or '.join(allowed)}")


async def list_body(
    db: AsyncSession, user_id: uuid.UUID, *, kind: str | None, start: date | None,
    end: date | None, limit: int, offset: int, updated_since: datetime | None,
) -> Page[s.BodyOut]:  # fmt: skip
    where: list[Any] = [FitnessBodyMetric.user_id == user_id]
    if kind is not None:
        where.append(FitnessBodyMetric.kind == kind)
    if start is not None:
        where.append(FitnessBodyMetric.measured_at >= datetime.combine(start, time(), UTC))
    if end is not None:
        where.append(
            FitnessBodyMetric.measured_at < datetime.combine(end + timedelta(days=1), time(), UTC)
        )
    if updated_since is not None:
        where.append(FitnessBodyMetric.updated_at > updated_since)
    q = (
        select(FitnessBodyMetric)
        .where(*where)
        .order_by(FitnessBodyMetric.measured_at.desc(), FitnessBodyMetric.id.desc())
    )
    cq = select(func.count()).select_from(FitnessBodyMetric).where(*where)
    return await _page(db, q, cq, limit, offset, body_out)


async def create_body(db: AsyncSession, user_id: uuid.UUID, body: s.BodyIn) -> s.BodyOut:
    old = await _by_client(db, FitnessBodyMetric, user_id, body.client_id)
    if old is not None:
        return body_out(old)
    _check_unit(body.kind, body.unit)
    v = body.model_dump()
    v["value"] = _dec(v["value"])
    b = FitnessBodyMetric(user_id=user_id, **v)
    db.add(b)
    await db.commit()
    await db.refresh(b)
    return body_out(b)


async def _body(db: AsyncSession, user_id: uuid.UUID, bid: int) -> FitnessBodyMetric:
    b = await db.scalar(
        select(FitnessBodyMetric)
        .where(FitnessBodyMetric.id == bid, FitnessBodyMetric.user_id == user_id)
        .with_for_update()
    )
    if b is None:
        raise _not_found("measurement")
    return b


async def patch_body(
    db: AsyncSession, user_id: uuid.UUID, bid: int, body: s.BodyPatch
) -> s.BodyOut:
    b = await _body(db, user_id, bid)
    changes = body.model_dump(exclude_unset=True)
    if any(v is None for v in changes.values()):
        raise FitnessError(422, "invalid_value", "fields cannot be null")
    _check_unit(changes.get("kind", b.kind), changes.get("unit", b.unit))
    if "value" in changes:
        changes["value"] = _dec(changes["value"])
    for k, v in changes.items():
        setattr(b, k, v)
    b.updated_at = _now()
    await db.commit()
    await db.refresh(b)
    return body_out(b)


async def delete_body(db: AsyncSession, user_id: uuid.UUID, bid: int) -> None:
    b = await _body(db, user_id, bid)
    await db.delete(b)
    _tomb(db, user_id, "body", str(bid))
    await db.commit()


# --- change sync --------------------------------------------------------------------------------


async def changes(
    db: AsyncSession, user_id: uuid.UUID, since: datetime, max_rows: int
) -> s.FitnessChangesOut:
    """Everything of the caller's that changed after `since` (the finance algorithm): the
    cursor is taken before reading; when a list is cut at `max_rows`, `truncated` is set and
    the cursor steps back to just before the oldest last row of the cut lists (duplicates are
    possible, gaps are not). Deleted (soft-deleted) rows come as tombstones only."""
    cursor = _now()
    cut: list[datetime] = []

    async def rows(model: Any, stamp: Any, *where: Any, order: Any = None) -> list[Any]:
        found = (
            await db.scalars(
                select(model)
                .where(model.user_id == user_id, stamp > since, *where)
                .order_by(stamp, order if order is not None else model.id)
                .limit(max_rows)
            )
        ).all()
        if len(found) == max_rows:
            cut.append(getattr(found[-1], stamp.key))
        return list(found)

    live = FitnessExercise.deleted_at.is_(None)
    exercises = await rows(FitnessExercise, FitnessExercise.updated_at, live)
    favorites = await rows(
        FitnessFavorite, FitnessFavorite.created_at, order=FitnessFavorite.exercise_ref
    )
    routines = await rows(FitnessRoutine, FitnessRoutine.updated_at,
                          FitnessRoutine.deleted_at.is_(None))  # fmt: skip
    programs = await rows(FitnessProgram, FitnessProgram.updated_at,
                          FitnessProgram.deleted_at.is_(None))  # fmt: skip
    schedule = await rows(FitnessScheduled, FitnessScheduled.updated_at)
    sessions = await rows(FitnessSession, FitnessSession.updated_at,
                          FitnessSession.deleted_at.is_(None))  # fmt: skip
    live_sessions = select(FitnessSession.id).where(
        FitnessSession.user_id == user_id, FitnessSession.deleted_at.is_(None)
    )
    sets = await rows(FitnessSet, FitnessSet.updated_at, FitnessSet.session_id.in_(live_sessions))
    body = await rows(FitnessBodyMetric, FitnessBodyMetric.updated_at)
    tombs = await rows(FitnessTombstone, FitnessTombstone.deleted_at)
    return s.FitnessChangesOut(
        cursor=min(cut) - timedelta(microseconds=1) if cut else cursor,
        truncated=bool(cut),
        exercises=[exercise_out(r) for r in exercises],
        favorites=[s.FavoriteOut(ref=f.exercise_ref, created_at=f.created_at) for f in favorites],
        routines=[routine_out(r) for r in routines],
        programs=[program_out(r) for r in programs],
        schedule=[scheduled_out(r) for r in schedule],
        sessions=[session_out(r) for r in sessions],
        sets=[set_out(r) for r in sets],
        body=[body_out(r) for r in body],
        deleted=[s.TombstoneOut(kind=t.kind, ref=t.ref, deleted_at=t.deleted_at) for t in tombs],
    )


# --- export and delete-all ----------------------------------------------------------------------


def _row(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in obj.__table__.columns:
        v = getattr(obj, col.key)
        if isinstance(v, Decimal):
            v = float(v)
        elif isinstance(v, uuid.UUID | datetime | date | time):
            v = v.isoformat() if not isinstance(v, uuid.UUID) else str(v)
        out[col.key] = v
    return out


async def export(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    """Every fitness row of the caller (deleted ones included, marked by deleted_at) and their
    Fitness Agent accounting. Never another user's row."""
    tables: dict[str, list[dict[str, Any]]] = {}
    for model in ALL_TABLES:
        owner = model.user_id  # type: ignore[attr-defined]
        rows = (await db.scalars(select(model).where(owner == user_id))).all()
        tables[model.__tablename__] = [_row(r) for r in rows]
    return {
        "format": "aureon-fitness-export",
        "version": 1,
        "exported_at": _now().isoformat(),
        "catalogue": {"source": "free-exercise-db", "commit": catalogue().meta.get("commit")},
        "tables": tables,
    }


async def delete_all(db: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    """Deletes every fitness row of the caller and leaves one `all` tombstone, so the
    person's other devices clear their copy on the next /changes. ai.usage rows have no
    user and stay (they are the budget's history)."""
    counts: dict[str, int] = {}
    for model in ALL_TABLES:
        owner = model.user_id  # type: ignore[attr-defined]
        res = await db.execute(delete(model).where(owner == user_id))
        counts[model.__tablename__] = int(res.rowcount or 0)  # type: ignore[attr-defined]
    _tomb(db, user_id, "all", "*")
    return counts


# --- Fitness Agent preferences -----------------------------------------------------------------


async def ai_preferences(db: AsyncSession, user_id: uuid.UUID) -> FitnessAiPreferences:
    row = await db.get(FitnessAiPreferences, user_id)
    if row is None:
        return FitnessAiPreferences(user_id=user_id, consent_external_ai=False, workflows={})
    return row


async def save_ai_preferences(
    db: AsyncSession, user_id: uuid.UUID, consent: bool | None, workflows: dict[str, bool] | None
) -> FitnessAiPreferences:
    row = await db.scalar(
        select(FitnessAiPreferences)
        .where(FitnessAiPreferences.user_id == user_id)
        .with_for_update()
    )
    if row is None:
        row = FitnessAiPreferences(user_id=user_id, consent_external_ai=False, workflows={})
        db.add(row)
    now = _now()
    if consent is not None:
        if consent and not row.consent_external_ai:
            row.consented_at = now
        if not consent:
            row.consented_at = None
        row.consent_external_ai = consent
    if workflows:
        row.workflows = {**(row.workflows or {}), **workflows}
    row.updated_at = now
    await db.commit()
    await db.refresh(row)
    return row


async def list_invocations(
    db: AsyncSession, user_id: uuid.UUID, limit: int, offset: int
) -> tuple[list[FitnessAiInvocation], int]:
    where = [FitnessAiInvocation.user_id == user_id]
    total = await db.scalar(select(func.count()).select_from(FitnessAiInvocation).where(*where))
    rows = (
        await db.scalars(
            select(FitnessAiInvocation)
            .where(*where)
            .order_by(FitnessAiInvocation.created_at.desc(), FitnessAiInvocation.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return list(rows), int(total or 0)


__all__ = ["FitnessError"]
