"""Fitness tables, schema `fitness` (docs/49-fitness.md, migration 0040).

Every row belongs to one user (`user_id` → core.users ON DELETE CASCADE); the API scopes every
query by it and answers 404 for another account's row, admins included.

- exercises            the user's custom exercises (catalogue ones are `cat:<id>` refs only)
- favorites            favourite exercise refs
- routines             workout templates; `items` is validated by the API and always written whole
- programs             a weekly schedule of routines (Monday = 0)
- scheduled_workouts   dated workouts and rest days; the app links Calendar / Todo / Reminder docs
- sessions             workouts: active → paused ↔ active → completed | abandoned
- session_sets         logged sets; FK (session_id, user_id) → sessions(id, user_id)
- active_state         free-form app state of the unfinished workout (rest timer, cursor, ...)
- body_metrics         bodyweight and measurements
- ai_preferences       consent + per-workflow switches for the Fitness Agent
- ai_invocations       one row per Fitness Agent call: purpose, model, tokens, cost (never content)
- tombstones           deletes, for GET /api/v1/fitness/changes
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Time,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "fitness"
USERS = "core.users.id"

EXERCISE_CATEGORIES = (
    "strength", "mobility", "stretching", "cardio", "bodyweight", "plyometrics", "other",
)  # fmt: skip
TRACKING = ("weight_reps", "reps", "duration", "distance_duration", "weight_duration")
ROUTINE_KINDS = ("custom", "push", "pull", "legs", "upper", "lower", "full_body")
PROGRAM_KINDS = ("ppl", "upper_lower", "full_body", "custom")
SESSION_STATUSES = ("active", "paused", "completed", "abandoned")
SET_TYPES = ("normal", "warmup", "drop", "failure")
BODY_KINDS = (
    "bodyweight", "body_fat_pct", "neck", "shoulders", "chest", "waist", "hips", "arm_l",
    "arm_r", "forearm_l", "forearm_r", "thigh_l", "thigh_r", "calf_l", "calf_r",
)  # fmt: skip
BODY_UNITS = ("kg", "lb", "cm", "in", "pct")
BODY_SOURCES = ("manual", "healthkit", "health_connect")
AI_OUTCOMES = ("ok", "error", "refused", "budget", "invalid_output")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def _ts(**kw: Any) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), **kw)


def _owner() -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey(USERS, ondelete="CASCADE"))


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))


class FitnessExercise(Base):
    __tablename__ = "exercises"
    __table_args__ = (
        CheckConstraint(_in("category", EXERCISE_CATEGORIES), name="category"),
        CheckConstraint(_in("level", ("beginner", "intermediate", "expert")), name="level"),
        CheckConstraint(
            "mechanic IS NULL OR mechanic IN ('compound', 'isolation')", name="mechanic"
        ),
        CheckConstraint("force IS NULL OR force IN ('push', 'pull', 'static')", name="force"),
        CheckConstraint(_in("tracking", TRACKING), name="tracking"),
        UniqueConstraint("user_id", "client_id", name="uq_exercises_user_id_client_id"),
        Index("ix_fitness_exercises_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(4000), server_default="")
    category: Mapped[str] = mapped_column(String(16))
    level: Mapped[str] = mapped_column(String(12), server_default="beginner")
    mechanic: Mapped[str | None] = mapped_column(String(12))
    force: Mapped[str | None] = mapped_column(String(8))
    equipment: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    primary_muscles: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    secondary_muscles: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    instructions: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    based_on: Mapped[str | None] = mapped_column(String(96))
    tracking: Mapped[str] = mapped_column(String(20), server_default="weight_reps")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FitnessFavorite(Base):
    __tablename__ = "favorites"
    __table_args__ = ({"schema": S},)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(USERS, ondelete="CASCADE"), primary_key=True
    )
    exercise_ref: Mapped[str] = mapped_column(String(96), primary_key=True)
    created_at: Mapped[datetime] = _ts()


class FitnessRoutine(Base):
    __tablename__ = "routines"
    __table_args__ = (
        CheckConstraint(_in("kind", ROUTINE_KINDS), name="kind"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("user_id", "client_id", name="uq_routines_user_id_client_id"),
        Index("ix_fitness_routines_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    notes: Mapped[str] = mapped_column(String(4000), server_default="")
    kind: Mapped[str] = mapped_column(String(16), server_default="custom")
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FitnessProgram(Base):
    __tablename__ = "programs"
    __table_args__ = (
        CheckConstraint(_in("kind", PROGRAM_KINDS), name="kind"),
        CheckConstraint("weeks IS NULL OR weeks BETWEEN 1 AND 104", name="weeks"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("user_id", "client_id", name="uq_programs_user_id_client_id"),
        Index("ix_fitness_programs_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(16), server_default="custom")
    weeks: Mapped[int | None] = mapped_column(SmallInteger)
    schedule: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    starts_on: Mapped[date] = mapped_column(Date)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    rest_policy: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FitnessScheduled(Base):
    __tablename__ = "scheduled_workouts"
    __table_args__ = (
        CheckConstraint("kind IN ('workout', 'rest')", name="kind"),
        CheckConstraint("status IN ('planned', 'done', 'skipped')", name="status"),
        UniqueConstraint("user_id", "client_id", name="uq_scheduled_workouts_user_id_client_id"),
        Index("ix_fitness_scheduled_workouts_user_id_scheduled_on", "user_id", "scheduled_on"),
        Index("ix_fitness_scheduled_workouts_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    scheduled_on: Mapped[date] = mapped_column(Date)
    start_time: Mapped[time | None] = mapped_column(Time)
    timezone: Mapped[str] = mapped_column(String(64), server_default="UTC")
    routine_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("fitness.routines.id", ondelete="SET NULL")
    )
    program_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("fitness.programs.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(8), server_default="workout")
    status: Mapped[str] = mapped_column(String(10), server_default="planned")
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("fitness.sessions.id", ondelete="SET NULL", use_alter=True)
    )
    calendar_doc_id: Mapped[str | None] = mapped_column(String(256))
    todo_doc_id: Mapped[str | None] = mapped_column(String(256))
    reminder_doc_id: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class FitnessSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(_in("status", SESSION_STATUSES), name="status"),
        CheckConstraint("paused_seconds >= 0", name="paused_seconds"),
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ended_after_start"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("id", "user_id", name="uq_sessions_id_user_id"),
        UniqueConstraint("user_id", "client_id", name="uq_sessions_user_id_client_id"),
        # One unfinished workout per user.
        Index(
            "uq_fitness_sessions_one_unfinished",
            "user_id",
            unique=True,
            postgresql_where=text("status IN ('active', 'paused') AND deleted_at IS NULL"),
        ),
        Index("ix_fitness_sessions_user_id_started_at", "user_id", text("started_at DESC")),
        Index("ix_fitness_sessions_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    routine_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("fitness.routines.id", ondelete="SET NULL")
    )
    scheduled_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("fitness.scheduled_workouts.id", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(10), server_default="active")
    started_at: Mapped[datetime] = _ts()
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_seconds: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    notes: Mapped[str] = mapped_column(String(4000), server_default="")
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FitnessSet(Base):
    __tablename__ = "session_sets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "user_id"],
            ["fitness.sessions.id", "fitness.sessions.user_id"],
            ondelete="CASCADE",
            name="fk_session_sets_session_id_user_id_sessions",
        ),
        CheckConstraint(_in("set_type", SET_TYPES), name="set_type"),
        CheckConstraint("reps IS NULL OR reps BETWEEN 0 AND 1000", name="reps"),
        CheckConstraint("weight_kg IS NULL OR weight_kg BETWEEN 0 AND 1500", name="weight_kg"),
        CheckConstraint("duration_s IS NULL OR duration_s BETWEEN 0 AND 86400", name="duration_s"),
        CheckConstraint(
            "distance_m IS NULL OR distance_m BETWEEN 0 AND 1000000", name="distance_m"
        ),
        CheckConstraint("rpe IS NULL OR rpe BETWEEN 1 AND 10", name="rpe"),
        CheckConstraint("rest_s IS NULL OR rest_s BETWEEN 0 AND 86400", name="rest_s"),
        UniqueConstraint("session_id", "client_id", name="uq_session_sets_session_id_client_id"),
        Index(
            "ix_fitness_session_sets_user_id_exercise_ref_completed_at",
            "user_id",
            "exercise_ref",
            "completed_at",
        ),
        Index("ix_fitness_session_sets_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str] = mapped_column(String(64))
    exercise_ref: Mapped[str] = mapped_column(String(96))
    exercise_name: Mapped[str] = mapped_column(String(120))
    exercise_position: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    set_index: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    set_type: Mapped[str] = mapped_column(String(10), server_default="normal")
    group_key: Mapped[str | None] = mapped_column(String(4))
    parent_set_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("fitness.session_sets.id", ondelete="SET NULL")
    )
    reps: Mapped[int | None] = mapped_column(SmallInteger)
    weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    duration_s: Mapped[int | None] = mapped_column(Integer)
    distance_m: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    rpe: Mapped[Decimal | None] = mapped_column(Numeric(3, 1))
    rest_s: Mapped[int | None] = mapped_column(Integer)
    completed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    substituted_from: Mapped[str | None] = mapped_column(String(96))
    notes: Mapped[str] = mapped_column(String(1000), server_default="")
    updated_at: Mapped[datetime] = _ts()


class FitnessActiveState(Base):
    __tablename__ = "active_state"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "user_id"],
            ["fitness.sessions.id", "fitness.sessions.user_id"],
            ondelete="CASCADE",
            name="fk_active_state_session_id_user_id_sessions",
        ),
        CheckConstraint("version >= 1", name="version"),
        {"schema": S},
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(USERS, ondelete="CASCADE"), primary_key=True
    )
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    device_id: Mapped[str] = mapped_column(String(64), server_default="")
    updated_at: Mapped[datetime] = _ts()


class FitnessBodyMetric(Base):
    __tablename__ = "body_metrics"
    __table_args__ = (
        CheckConstraint(_in("kind", BODY_KINDS), name="kind"),
        CheckConstraint(_in("unit", BODY_UNITS), name="unit"),
        CheckConstraint(_in("source", BODY_SOURCES), name="source"),
        CheckConstraint("value > 0", name="value"),
        UniqueConstraint("user_id", "client_id", name="uq_body_metrics_user_id_client_id"),
        Index("ix_fitness_body_metrics_user_id_kind_measured_at", "user_id", "kind", "measured_at"),
        Index("ix_fitness_body_metrics_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str] = mapped_column(String(20))
    value: Mapped[Decimal] = mapped_column(Numeric(7, 2))
    unit: Mapped[str] = mapped_column(String(4))
    source: Mapped[str] = mapped_column(String(16), server_default="manual")
    note: Mapped[str] = mapped_column(String(500), server_default="")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class FitnessAiPreferences(Base):
    __tablename__ = "ai_preferences"
    __table_args__ = ({"schema": S},)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(USERS, ondelete="CASCADE"), primary_key=True
    )
    consent_external_ai: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {workflow: bool}; a missing workflow is off.
    workflows: Mapped[dict[str, bool]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = _ts()


class FitnessAiInvocation(Base):
    __tablename__ = "ai_invocations"
    __table_args__ = (
        CheckConstraint(_in("outcome", AI_OUTCOMES), name="outcome"),
        Index("ix_fitness_ai_invocations_user_id_created_at", "user_id", "created_at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    workflow: Mapped[str] = mapped_column(String(32))
    purpose: Mapped[str] = mapped_column(String(200))
    usage_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("ai.usage.id", ondelete="SET NULL")
    )
    provider: Mapped[str] = mapped_column(String(16), server_default="anthropic")
    model: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    input_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cache_read_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cache_write_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(14, 6), server_default=text("0"))
    latency_ms: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(String(64))
    data_categories: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = _ts()


class FitnessTombstone(Base):
    __tablename__ = "tombstones"
    __table_args__ = (
        Index("ix_fitness_tombstones_user_id_deleted_at", "user_id", "deleted_at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = mapped_column(String(24))
    ref: Mapped[str] = mapped_column(String(128))
    deleted_at: Mapped[datetime] = _ts()


# Every fitness table, children first: the order DELETE /data and the export use.
ALL_TABLES: tuple[type[Base], ...] = (
    FitnessActiveState,
    FitnessSet,
    FitnessScheduled,
    FitnessSession,
    FitnessRoutine,
    FitnessProgram,
    FitnessExercise,
    FitnessFavorite,
    FitnessBodyMetric,
    FitnessAiInvocation,
    FitnessAiPreferences,
    FitnessTombstone,
)
