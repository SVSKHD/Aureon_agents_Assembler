"""Fitness API shapes (docs/49-fitness.md; the contract is the app's docs/fitness-api.md).

Inputs forbid unknown fields and cap every size. Weights are kg, durations seconds, distances
metres; numbers go out as JSON numbers.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.fitness.catalogue import EQUIPMENT, MUSCLES

# --- vocabulary -------------------------------------------------------------------------------

Muscle = Literal[
    "abdominals", "abductors", "adductors", "biceps", "calves", "chest", "forearms", "glutes",
    "hamstrings", "lats", "lower back", "middle back", "neck", "quadriceps", "shoulders",
    "traps", "triceps",
]  # fmt: skip
Equipment = Literal[
    "bands", "barbell", "body only", "cable", "dumbbell", "e-z curl bar", "exercise ball",
    "foam roll", "kettlebells", "machine", "medicine ball", "other",
]  # fmt: skip
assert set(Muscle.__args__) == set(MUSCLES) and set(Equipment.__args__) == set(EQUIPMENT)  # type: ignore[attr-defined]

CustomCategory = Literal[
    "strength", "mobility", "stretching", "cardio", "bodyweight", "plyometrics", "other"
]
Level = Literal["beginner", "intermediate", "expert"]
Mechanic = Literal["compound", "isolation"]
Force = Literal["push", "pull", "static"]
Tracking = Literal["weight_reps", "reps", "duration", "distance_duration", "weight_duration"]
SetType = Literal["normal", "warmup", "drop", "failure"]
RoutineKind = Literal["custom", "push", "pull", "legs", "upper", "lower", "full_body"]
ProgramKind = Literal["ppl", "upper_lower", "full_body", "custom"]
SessionStatus = Literal["active", "paused", "completed", "abandoned"]
SessionAction = Literal["pause", "resume", "complete", "abandon"]
BodyKind = Literal[
    "bodyweight", "body_fat_pct", "neck", "shoulders", "chest", "waist", "hips", "arm_l",
    "arm_r", "forearm_l", "forearm_r", "thigh_l", "thigh_r", "calf_l", "calf_r",
]  # fmt: skip
BodyUnit = Literal["kg", "lb", "cm", "in", "pct"]
BodySource = Literal["manual", "healthkit", "health_connect"]
RecordKind = Literal["max_weight", "max_reps", "max_volume", "max_duration"]

REF_PATTERN = r"^(cat:[0-9A-Za-z_-]{1,90}|custom:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"  # noqa: E501
ExerciseRef = Annotated[str, StringConstraints(pattern=REF_PATTERN, max_length=96)]
ClientId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LongText = Annotated[str, StringConstraints(max_length=4000)]
Note = Annotated[str, StringConstraints(max_length=1000)]
GroupKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]{1,4}$")]
Clock = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
DocId = Annotated[str, StringConstraints(min_length=1, max_length=256)]
DeviceId = Annotated[str, StringConstraints(max_length=64)]


def _round2(v: float | None) -> float | None:
    return None if v is None else round(v, 2)


Kg = Annotated[float, Field(ge=0, le=1500), AfterValidator(_round2)]
Metres = Annotated[float, Field(ge=0, le=1_000_000), AfterValidator(_round2)]
Seconds = Annotated[int, Field(ge=0, le=86_400)]
Reps = Annotated[int, Field(ge=0, le=1000)]
Rpe = Annotated[float, Field(ge=1, le=10), AfterValidator(lambda v: round(v, 1))]


def _unique[T](values: list[T]) -> list[T]:
    return list(dict.fromkeys(values))


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _aware(v: datetime | None) -> datetime | None:
    if v is not None and v.tzinfo is None:
        raise ValueError("a time needs a UTC offset")
    return v


Aware = Annotated[datetime, AfterValidator(_aware)]

# --- exercises --------------------------------------------------------------------------------


class ExerciseIn(_In):
    client_id: ClientId | None = None
    name: Name
    description: LongText = ""
    category: CustomCategory = "strength"
    level: Level = "beginner"
    mechanic: Mechanic | None = None
    force: Force | None = None
    equipment: Annotated[list[Equipment], Field(max_length=12), AfterValidator(_unique)] = []
    primary_muscles: Annotated[list[Muscle], Field(max_length=17), AfterValidator(_unique)] = []
    secondary_muscles: Annotated[list[Muscle], Field(max_length=17), AfterValidator(_unique)] = []
    instructions: Annotated[
        list[Annotated[str, StringConstraints(max_length=1000)]], Field(max_length=30)
    ] = []
    based_on: ExerciseRef | None = None
    tracking: Tracking = "weight_reps"


class ExercisePatch(_In):
    name: Name | None = None
    description: LongText | None = None
    category: CustomCategory | None = None
    level: Level | None = None
    mechanic: Mechanic | None = None
    force: Force | None = None
    equipment: Annotated[list[Equipment], Field(max_length=12), AfterValidator(_unique)] | None = (
        None
    )
    primary_muscles: (
        Annotated[list[Muscle], Field(max_length=17), AfterValidator(_unique)] | None
    ) = None
    secondary_muscles: (
        Annotated[list[Muscle], Field(max_length=17), AfterValidator(_unique)] | None
    ) = None
    instructions: (
        Annotated[list[Annotated[str, StringConstraints(max_length=1000)]], Field(max_length=30)]
        | None
    ) = None
    based_on: ExerciseRef | None = None
    tracking: Tracking | None = None


class ExerciseOut(BaseModel):
    id: uuid.UUID
    ref: str
    client_id: str | None
    name: str
    description: str
    category: str
    level: str
    mechanic: str | None
    force: str | None
    equipment: list[str]
    primary_muscles: list[str]
    secondary_muscles: list[str]
    instructions: list[str]
    based_on: str | None
    tracking: str
    created_at: datetime
    updated_at: datetime


class FavoriteOut(BaseModel):
    ref: str
    created_at: datetime


class Items[T](BaseModel):
    items: list[T]


# --- routines ---------------------------------------------------------------------------------


class DropSet(_In):
    weight_pct: Annotated[float, Field(gt=0, le=100)] | None = None
    weight_kg: Kg | None = None
    reps: Reps

    @model_validator(mode="after")
    def _one_weight(self) -> DropSet:
        if (self.weight_pct is None) == (self.weight_kg is None):
            raise ValueError("a drop set has weight_pct or weight_kg (one of them)")
        return self


class RoutineItem(_In):
    exercise_ref: ExerciseRef
    position: Annotated[int, Field(ge=0, le=999)] = 0
    group_key: GroupKey | None = None
    set_type: SetType = "normal"
    sets: Annotated[int, Field(ge=1, le=20)] = 3
    reps_min: Reps | None = None
    reps_max: Reps | None = None
    weight_kg: Kg | None = None
    duration_s: Seconds | None = None
    rest_s: Annotated[int, Field(ge=0, le=3600)] | None = None
    drop_sets: Annotated[list[DropSet], Field(max_length=10)] = []
    notes: Annotated[str, StringConstraints(max_length=500)] = ""

    @model_validator(mode="after")
    def _range(self) -> RoutineItem:
        if (
            self.reps_min is not None
            and self.reps_max is not None
            and self.reps_min > self.reps_max
        ):
            raise ValueError("reps_min is more than reps_max")
        return self


RoutineItems = Annotated[list[RoutineItem], Field(max_length=60)]


class RoutineIn(_In):
    client_id: ClientId | None = None
    name: Name
    notes: LongText = ""
    kind: RoutineKind = "custom"
    items: RoutineItems = []


class RoutinePatch(_In):
    version: Annotated[int, Field(ge=1)]
    name: Name | None = None
    notes: LongText | None = None
    kind: RoutineKind | None = None
    items: RoutineItems | None = None


class RoutineOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    name: str
    notes: str
    kind: str
    items: list[dict[str, Any]]
    version: int
    created_at: datetime
    updated_at: datetime


class TemplateIn(_In):
    """Optional: a client_id makes a retried template request return the same routines."""

    client_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,48}$")] | None = None


# --- programs and the schedule ----------------------------------------------------------------


class ProgramDay(_In):
    weekday: Annotated[int, Field(ge=0, le=6)]  # Monday = 0
    routine_id: uuid.UUID | None = None  # None = rest


class RestPolicy(_In):
    min_rest_days_same_muscle: Annotated[int, Field(ge=0, le=6)] | None = None


def _unique_days(days: list[ProgramDay]) -> list[ProgramDay]:
    if len({d.weekday for d in days}) != len(days):
        raise ValueError("each weekday at most once")
    return sorted(days, key=lambda d: d.weekday)


ProgramSchedule = Annotated[list[ProgramDay], Field(max_length=7), AfterValidator(_unique_days)]


class ProgramIn(_In):
    client_id: ClientId | None = None
    name: Name
    kind: ProgramKind = "custom"
    weeks: Annotated[int, Field(ge=1, le=104)] | None = None
    schedule: ProgramSchedule = []
    starts_on: date
    active: bool = True
    rest_policy: RestPolicy = RestPolicy()


class ProgramPatch(_In):
    version: Annotated[int, Field(ge=1)]
    name: Name | None = None
    kind: ProgramKind | None = None
    weeks: Annotated[int, Field(ge=1, le=104)] | None = None
    schedule: ProgramSchedule | None = None
    starts_on: date | None = None
    active: bool | None = None
    rest_policy: RestPolicy | None = None


class ProgramOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    name: str
    kind: str
    weeks: int | None
    schedule: list[dict[str, Any]]
    starts_on: date
    active: bool
    rest_policy: dict[str, Any]
    version: int
    created_at: datetime
    updated_at: datetime


class GenerateIn(_In):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: date = Field(alias="from")
    weeks: Annotated[int, Field(ge=1, le=26)] = 4
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "UTC"
    start_time: Clock | None = None


class ScheduledIn(_In):
    client_id: ClientId | None = None
    scheduled_on: date
    start_time: Clock | None = None
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "UTC"
    routine_id: uuid.UUID | None = None
    program_id: uuid.UUID | None = None
    kind: Literal["workout", "rest"] = "workout"
    status: Literal["planned", "done", "skipped"] = "planned"
    calendar_doc_id: DocId | None = None
    todo_doc_id: DocId | None = None
    reminder_doc_id: DocId | None = None


class ScheduledPatch(_In):
    scheduled_on: date | None = None
    start_time: Clock | None = None
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    routine_id: uuid.UUID | None = None
    program_id: uuid.UUID | None = None
    kind: Literal["workout", "rest"] | None = None
    status: Literal["planned", "done", "skipped"] | None = None
    session_id: uuid.UUID | None = None
    calendar_doc_id: DocId | None = None
    todo_doc_id: DocId | None = None
    reminder_doc_id: DocId | None = None


class ScheduledOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    scheduled_on: date
    start_time: str | None
    timezone: str
    routine_id: uuid.UUID | None
    program_id: uuid.UUID | None
    kind: str
    status: str
    session_id: uuid.UUID | None
    calendar_doc_id: str | None
    todo_doc_id: str | None
    reminder_doc_id: str | None
    created_at: datetime
    updated_at: datetime


# --- sessions and sets ------------------------------------------------------------------------


class SessionIn(_In):
    client_id: ClientId
    routine_id: uuid.UUID | None = None
    scheduled_id: uuid.UUID | None = None
    name: Name | None = None
    # When the workout really started (offline start); default now.
    started_at: Aware | None = None


class SessionPatch(_In):
    version: Annotated[int, Field(ge=1)]
    name: Name | None = None
    notes: LongText | None = None
    started_at: Aware | None = None
    ended_at: Aware | None = None
    action: SessionAction | None = None


class FitnessSessionOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    routine_id: uuid.UUID | None
    scheduled_id: uuid.UUID | None
    name: str
    status: str
    started_at: datetime
    ended_at: datetime | None
    paused_at: datetime | None
    paused_seconds: int
    notes: str
    version: int
    created_at: datetime
    updated_at: datetime


class SetIn(_In):
    client_id: ClientId
    exercise_ref: ExerciseRef
    exercise_name: Name | None = None  # default: the catalogue or custom exercise's name
    exercise_position: Annotated[int, Field(ge=0, le=999)] = 0
    set_index: Annotated[int, Field(ge=0, le=999)] = 0
    set_type: SetType = "normal"
    group_key: GroupKey | None = None
    parent_set_id: Annotated[int, Field(ge=1)] | None = None
    reps: Reps | None = None
    weight_kg: Kg | None = None
    duration_s: Seconds | None = None
    distance_m: Metres | None = None
    rpe: Rpe | None = None
    rest_s: Seconds | None = None
    completed: bool = False
    completed_at: Aware | None = None
    substituted_from: ExerciseRef | None = None
    notes: Note = ""


class SetBatchIn(_In):
    sets: Annotated[list[SetIn], Field(min_length=1, max_length=100)]

    @field_validator("sets")
    @classmethod
    def _distinct(cls, v: list[SetIn]) -> list[SetIn]:
        if len({s.client_id for s in v}) != len(v):
            raise ValueError("client_id must be unique within a batch")
        return v


class SetPatch(_In):
    """Only the fields sent change; `null` clears a nullable one."""

    exercise_ref: ExerciseRef | None = None
    exercise_name: Name | None = None
    exercise_position: Annotated[int, Field(ge=0, le=999)] | None = None
    set_index: Annotated[int, Field(ge=0, le=999)] | None = None
    set_type: SetType | None = None
    group_key: GroupKey | None = None
    parent_set_id: Annotated[int, Field(ge=1)] | None = None
    reps: Reps | None = None
    weight_kg: Kg | None = None
    duration_s: Seconds | None = None
    distance_m: Metres | None = None
    rpe: Rpe | None = None
    rest_s: Seconds | None = None
    completed: bool | None = None
    completed_at: Aware | None = None
    substituted_from: ExerciseRef | None = None
    notes: Note | None = None


class SetOut(BaseModel):
    id: int
    session_id: uuid.UUID
    client_id: str
    exercise_ref: str
    exercise_name: str
    exercise_position: int
    set_index: int
    set_type: str
    group_key: str | None
    parent_set_id: int | None
    reps: int | None
    weight_kg: float | None
    duration_s: int | None
    distance_m: float | None
    rpe: float | None
    rest_s: int | None
    completed: bool
    completed_at: datetime | None
    substituted_from: str | None
    notes: str
    updated_at: datetime


class PreviousOut(BaseModel):
    session_id: uuid.UUID
    started_at: datetime
    sets: list[SetOut]


class SessionDetail(FitnessSessionOut):
    sets: list[SetOut]
    previous: list[PreviousOut]


class ActiveOut(BaseModel):
    session: FitnessSessionOut
    sets: list[SetOut]
    state: dict[str, Any] | None
    state_version: int


class ActiveStateIn(_In):
    session_id: uuid.UUID
    version: Annotated[int, Field(ge=0)]  # the version last seen; 0 = none yet
    state: dict[str, Any]
    device_id: DeviceId = ""


class ActiveStateOut(BaseModel):
    session_id: uuid.UUID
    state: dict[str, Any]
    version: int
    device_id: str
    updated_at: datetime


# --- records, stats, body ---------------------------------------------------------------------


class RecordOut(BaseModel):
    exercise_ref: str
    exercise_name: str
    kind: RecordKind
    value: float
    reps: int | None
    weight_kg: float | None
    session_id: uuid.UUID
    set_id: int | None
    achieved_at: datetime


class WeekOut(BaseModel):
    week_start: date
    sessions: int
    sets: int
    volume_kg: float
    minutes: float


class MuscleOut(BaseModel):
    muscle: str
    sets: int
    volume_kg: float


class FitnessStatsOut(BaseModel):
    from_: date = Field(serialization_alias="from")
    to: date
    sessions: int
    scheduled: int
    completed_scheduled: int
    weeks: list[WeekOut]
    muscles: list[MuscleOut]
    streak_days: int
    rest_days: int
    last_workout_at: datetime | None


Value = Annotated[float, Field(gt=0, le=99_999.99), AfterValidator(_round2)]


class BodyIn(_In):
    client_id: ClientId | None = None
    measured_at: Aware
    kind: BodyKind
    value: Value
    unit: BodyUnit
    source: BodySource = "manual"
    note: Annotated[str, StringConstraints(max_length=500)] = ""


class BodyPatch(_In):
    measured_at: Aware | None = None
    kind: BodyKind | None = None
    value: Value | None = None
    unit: BodyUnit | None = None
    source: BodySource | None = None
    note: Annotated[str, StringConstraints(max_length=500)] | None = None


class BodyOut(BaseModel):
    id: int
    client_id: str | None
    measured_at: datetime
    kind: str
    value: float
    unit: str
    source: str
    note: str
    created_at: datetime
    updated_at: datetime


# --- history, sync, export, delete -----------------------------------------------------------


class HistoryEntry(BaseModel):
    session_id: uuid.UUID
    started_at: datetime
    sets: list[SetOut]


class TombstoneOut(BaseModel):
    kind: str
    ref: str
    deleted_at: datetime


class FitnessChangesOut(BaseModel):
    cursor: datetime
    truncated: bool
    exercises: list[ExerciseOut]
    favorites: list[FavoriteOut]
    routines: list[RoutineOut]
    programs: list[ProgramOut]
    schedule: list[ScheduledOut]
    sessions: list[FitnessSessionOut]
    sets: list[SetOut]
    body: list[BodyOut]
    deleted: list[TombstoneOut]


DELETE_PHRASE = "delete all my fitness data"


class DeleteDataIn(_In):
    confirm: Annotated[str, StringConstraints(max_length=100)]


class DeleteDataOut(BaseModel):
    deleted: dict[str, int]
