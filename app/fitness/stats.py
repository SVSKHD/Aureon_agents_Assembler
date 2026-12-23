"""Personal records and statistics: pure functions over rows (docs/49-fitness.md).

Nothing here invents a value. Records come from completed, non-warm-up sets only; an
estimated one-rep max is never computed, let alone counted. Statistics over no rows are
zeros, empty lists and nulls.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class SetRow:
    id: int
    session_id: uuid.UUID
    exercise_ref: str
    exercise_name: str
    set_type: str
    completed: bool
    reps: int | None
    weight_kg: float | None
    duration_s: int | None
    completed_at: datetime | None
    session_started_at: datetime

    @property
    def counts(self) -> bool:
        """Counted for records and volume: completed and not a warm-up."""
        return self.completed and self.set_type != "warmup"

    @property
    def at(self) -> datetime:
        return self.completed_at or self.session_started_at

    @property
    def volume(self) -> float:
        return (self.weight_kg or 0.0) * (self.reps or 0)


@dataclass(frozen=True, slots=True)
class Record:
    exercise_ref: str
    exercise_name: str
    kind: str
    value: float
    reps: int | None
    weight_kg: float | None
    session_id: uuid.UUID
    set_id: int | None
    achieved_at: datetime


def _first_best[T](items: Iterable[T], key: Callable[[T], tuple[float, ...]]) -> T | None:
    """The item with the highest key; ties go to the earliest (items come oldest first)."""
    best: T | None = None
    best_key: tuple[float, ...] | None = None
    for it in items:
        k = key(it)
        if best_key is None or k > best_key:
            best, best_key = it, k
    return best


def personal_records(rows: Iterable[SetRow]) -> list[Record]:
    """Per exercise: max weight (with its reps), max reps (with its weight), max volume in
    one session, longest duration. A kind is left out when its value would be 0."""
    by_ref: dict[str, list[SetRow]] = defaultdict(list)
    for r in sorted((r for r in rows if r.counts), key=lambda r: (r.at, r.id)):
        by_ref[r.exercise_ref].append(r)
    out: list[Record] = []
    for ref, sets in sorted(by_ref.items()):
        name = sets[-1].exercise_name  # the latest name it was logged under

        def rec(kind: str, value: float, s: SetRow | None, session_id: uuid.UUID,
                at: datetime, ref: str = ref, name: str = name) -> Record:  # fmt: skip
            return Record(
                exercise_ref=ref, exercise_name=name, kind=kind, value=round(value, 2),
                reps=s.reps if s else None, weight_kg=s.weight_kg if s else None,
                session_id=session_id, set_id=s.id if s else None, achieved_at=at,
            )  # fmt: skip

        heavy = _first_best(
            (s for s in sets if (s.weight_kg or 0) > 0),
            lambda s: (s.weight_kg or 0.0, float(s.reps or 0)),
        )
        if heavy is not None:
            out.append(rec("max_weight", heavy.weight_kg or 0.0, heavy, heavy.session_id, heavy.at))
        most = _first_best(
            (s for s in sets if (s.reps or 0) > 0),
            lambda s: (float(s.reps or 0), s.weight_kg or 0.0),
        )
        if most is not None:
            out.append(rec("max_reps", float(most.reps or 0), most, most.session_id, most.at))
        per_session: dict[uuid.UUID, list[SetRow]] = defaultdict(list)
        for s in sets:
            per_session[s.session_id].append(s)
        volumes = [
            (sum(s.volume for s in ss), sid, max(s.at for s in ss))
            for sid, ss in per_session.items()
        ]
        volumes.sort(key=lambda v: v[2])
        top = _first_best(volumes, lambda v: (v[0],))
        if top is not None and top[0] > 0:
            out.append(rec("max_volume", top[0], None, top[1], top[2]))
        longest = _first_best(
            (s for s in sets if (s.duration_s or 0) > 0), lambda s: (float(s.duration_s or 0),)
        )
        if longest is not None:
            out.append(
                rec("max_duration", float(longest.duration_s or 0), longest,
                    longest.session_id, longest.at)
            )  # fmt: skip
    return out


# --- statistics ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SessionRow:
    id: uuid.UUID
    started_at: datetime
    ended_at: datetime | None
    paused_seconds: int


@dataclass(frozen=True, slots=True)
class ScheduledRow:
    scheduled_on: date
    kind: str
    status: str


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def minutes(s: SessionRow) -> float:
    if s.ended_at is None:
        return 0.0
    seconds = (s.ended_at - s.started_at).total_seconds() - s.paused_seconds
    return max(seconds, 0.0) / 60.0


def stats(
    *,
    sessions: Sequence[SessionRow],
    sets: Sequence[SetRow],
    scheduled: Sequence[ScheduledRow],
    start: date,
    end: date,
    tz: ZoneInfo,
    muscles_of: Callable[[str], Sequence[str]],
    last_workout_at: datetime | None,
) -> dict[str, object]:
    """`sessions` are the completed sessions that started in [start, end] (local days in `tz`);
    `sets` are their sets. Weeks start on Monday; every week of the range is listed."""
    day_of = {s.id: s.started_at.astimezone(tz).date() for s in sessions}
    weeks: dict[date, dict[str, float]] = {}
    w = week_start(start)
    while w <= end:
        weeks[w] = {"sessions": 0, "sets": 0, "volume_kg": 0.0, "minutes": 0.0}
        w += timedelta(days=7)
    for s in sessions:
        bucket = weeks[week_start(day_of[s.id])]
        bucket["sessions"] += 1
        bucket["minutes"] += minutes(s)
    muscles: dict[str, dict[str, float]] = {}
    for r in sets:
        if not r.counts or r.session_id not in day_of:
            continue
        bucket = weeks[week_start(day_of[r.session_id])]
        bucket["sets"] += 1
        bucket["volume_kg"] += r.volume
        for m in muscles_of(r.exercise_ref):
            mb = muscles.setdefault(m, {"sets": 0, "volume_kg": 0.0})
            mb["sets"] += 1
            mb["volume_kg"] += r.volume
    workout_days = sorted(set(day_of.values()))
    streak = 0
    if workout_days and workout_days[-1] >= end - timedelta(days=1):
        d = workout_days[-1]
        days = set(workout_days)
        while d in days:
            streak += 1
            d -= timedelta(days=1)
    rest_days = 0
    if workout_days:
        span = (end - workout_days[0]).days + 1
        rest_days = span - len(workout_days)
    planned = [x for x in scheduled if x.kind == "workout"]
    return {
        "from_": start,
        "to": end,
        "sessions": len(sessions),
        "scheduled": len(planned),
        "completed_scheduled": sum(1 for x in planned if x.status == "done"),
        "weeks": [
            {
                "week_start": k,
                "sessions": int(v["sessions"]),
                "sets": int(v["sets"]),
                "volume_kg": round(v["volume_kg"], 2),
                "minutes": round(v["minutes"], 1),
            }
            for k, v in weeks.items()
        ],
        "muscles": [
            {"muscle": m, "sets": int(v["sets"]), "volume_kg": round(v["volume_kg"], 2)}
            for m, v in sorted(muscles.items(), key=lambda kv: (-kv[1]["sets"], kv[0]))
        ],
        "streak_days": streak,
        "rest_days": rest_days,
        "last_workout_at": last_workout_at,
    }


__all__ = [
    "Record",
    "ScheduledRow",
    "SessionRow",
    "SetRow",
    "minutes",
    "personal_records",
    "stats",
    "week_start",
]
