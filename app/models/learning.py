"""Learning Studio tables, schema `learning` (docs/51-learning.md, migration 0051).

Every row belongs to one user (`user_id` → core.users ON DELETE CASCADE); the API scopes every
query by it and answers 404 for another account's row, admins included.

- evidence        append-only record of one practice or assessment outcome on one concept.
                  Mastery, the dashboard gauges and the history are all computed from these
                  rows by app/learning/mastery.py (deterministic, never an LLM); nothing stores
                  a score that could drift from its evidence.
- cards           Memory Lab cards with their spaced-repetition state (app/learning/srs.py).
                  A review is also an `evidence` row (activity flashcard / reverse_card).
- preferences     intervals, mentor language and voice, AI switch, revision suggestions.
- ai_invocations  one row per Learning AI call: purpose, why, model, tokens, cost, duration
                  (never content).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "learning"
USERS = "core.users.id"

# What was practised. The skill an activity counts toward is fixed by the server
# (app/learning/mastery.py ACTIVITY_SKILL), never chosen by the client.
ACTIVITIES = (
    "concept_check",
    "predict_output",
    "concept_compare",
    "teach_back",
    "flashcard",
    "reverse_card",
    "fill_missing",
    "write_from_memory",
    "code_completion",
    "learn_by_doing",
    "build",
    "speed",
    "fix_bug",
    "code_detective",
    "incident",
    "challenge",
    "system_design",
    "reverse_engineering",
    "mock_interview",
)
MODES = ("mentor", "practice", "exam")
OUTCOMES = ("pass", "partial", "fail")
# How the outcome was decided: tests / exact answer (deterministic), the AI (teach-back,
# semantic feedback) or the learner's own grade (a flashcard "I remembered").
VERIFIERS = ("tests", "exact", "ai", "self")
CARD_KINDS = ("syntax", "reverse", "completion", "predict", "mistake", "association", "concept")
CARD_SOURCES = ("lesson", "note", "mistake", "chat", "manual")
AI_OUTCOMES = ("ok", "error", "refused", "budget", "invalid_output")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def _ts(**kw: Any) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), **kw)


def _owner() -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey(USERS, ondelete="CASCADE"))


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))


class LearningEvidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (
        CheckConstraint(_in("activity", ACTIVITIES), name="activity"),
        CheckConstraint(_in("mode", MODES), name="mode"),
        CheckConstraint(_in("outcome", OUTCOMES), name="outcome"),
        CheckConstraint(_in("verified_by", VERIFIERS), name="verified_by"),
        CheckConstraint("score >= 0 AND score <= 1", name="score"),
        CheckConstraint("hints_used >= 0", name="hints_used"),
        CheckConstraint("attempt >= 1", name="attempt"),
        UniqueConstraint("user_id", "client_id", name="uq_evidence_user_id_client_id"),
        Index("ix_learning_evidence_user_id_concept", "user_id", "concept", "created_at"),
        Index("ix_learning_evidence_user_id_created_at", "user_id", "created_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str] = mapped_column(String(64))
    pack: Mapped[str] = mapped_column(String(32))
    pack_version: Mapped[str] = mapped_column(String(16))
    concept: Mapped[str] = mapped_column(String(160))
    item_id: Mapped[str] = mapped_column(String(96))
    activity: Mapped[str] = mapped_column(String(24))
    mode: Mapped[str] = mapped_column(String(8))
    outcome: Mapped[str] = mapped_column(String(8))
    score: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    attempt: Mapped[int] = mapped_column(SmallInteger, server_default="1")
    hints_used: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    solution_shown: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    verified_by: Mapped[str] = mapped_column(String(8))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _ts()


class LearningCard(Base):
    __tablename__ = "cards"
    __table_args__ = (
        CheckConstraint(_in("kind", CARD_KINDS), name="kind"),
        CheckConstraint(_in("source", CARD_SOURCES), name="source"),
        CheckConstraint("stage >= 0 AND stage <= 12", name="stage"),
        CheckConstraint("ease >= 0.5 AND ease <= 2", name="ease"),
        UniqueConstraint("user_id", "client_id", name="uq_cards_user_id_client_id"),
        Index("ix_learning_cards_user_id_due_on", "user_id", "due_on"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    concept: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(12))
    front: Mapped[str] = mapped_column(String(4000))
    back: Mapped[str] = mapped_column(String(8000))
    source: Mapped[str] = mapped_column(String(8), server_default="lesson")
    source_ref: Mapped[str | None] = mapped_column(String(96))
    stage: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    ease: Mapped[Decimal] = mapped_column(Numeric(3, 2), server_default="1.00")
    interval_days: Mapped[int] = mapped_column(Integer, server_default="0")
    due_on: Mapped[date] = mapped_column(Date)
    reps: Mapped[int] = mapped_column(Integer, server_default="0")
    lapses: Mapped[int] = mapped_column(Integer, server_default="0")
    last_review_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LearningPreferences(Base):
    __tablename__ = "preferences"
    __table_args__ = (
        CheckConstraint("mentor_language IN ('en', 'te')", name="mentor_language"),
        CheckConstraint("revision_suggestions IN ('off', 'ask')", name="revision_suggestions"),
        {"schema": S},
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(USERS, ondelete="CASCADE"), primary_key=True
    )
    intervals: Mapped[list[int]] = mapped_column(
        JSONB, server_default=text("'[1, 3, 7, 14, 30, 60]'::jsonb")
    )
    ai_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    ai_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mentor_language: Mapped[str] = mapped_column(String(2), server_default="en")
    voice: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    revision_suggestions: Mapped[str] = mapped_column(String(4), server_default="ask")
    updated_at: Mapped[datetime] = _ts()


class LearningAiInvocation(Base):
    __tablename__ = "ai_invocations"
    __table_args__ = (
        CheckConstraint(_in("outcome", AI_OUTCOMES), name="outcome"),
        Index("ix_learning_ai_invocations_user_id_created_at", "user_id", "created_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    purpose: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(200))
    concept: Mapped[str | None] = mapped_column(String(160))
    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(96))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(String(40))
    mode: Mapped[str | None] = mapped_column(String(8))
    usage_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = _ts()


# --- courses (migration 0053) ---------------------------------------------------------------
COURSE_STATUSES = ("draft", "building", "published", "archived")
LESSON_STATUSES = ("planned", "generating", "generated", "validated", "failed", "removed")
JOB_KINDS = ("plan", "revise", "lessons", "more")
JOB_STATUSES = ("running", "needs_approval", "done", "failed", "cancelled")
COURSE_SOURCES = ("custom", "pack")
RUNS = ("javascript", "typescript", "none")


class LearningCourse(Base):
    """One course of one person. `plan` is the approved syllabus (modules in order, lessons with
    stable concept ids); `pending_plan` a revision waiting for approval."""

    __tablename__ = "courses"
    __table_args__ = (
        CheckConstraint(_in("status", COURSE_STATUSES), name="status"),
        CheckConstraint(
            _in("level", ("beginner", "intermediate", "advanced", "expert")), name="level"
        ),
        CheckConstraint(_in("run", RUNS), name="run"),
        CheckConstraint(_in("source", COURSE_SOURCES), name="source"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("user_id", "client_id", name="uq_courses_user_id_client_id"),
        UniqueConstraint("user_id", "pack_id", name="uq_courses_user_id_pack_id"),
        Index("ix_learning_courses_user_id_updated_at", "user_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    technology: Mapped[str] = mapped_column(String(32))
    technology_name: Mapped[str] = mapped_column(String(80))
    category: Mapped[str] = mapped_column(String(32))
    level: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(120))
    objective: Mapped[str] = mapped_column(String(1200))
    language: Mapped[str] = mapped_column(String(32), server_default="none")
    run: Mapped[str] = mapped_column(String(12), server_default="none")
    status: Mapped[str] = mapped_column(String(12), server_default="draft")
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    request: Mapped[str] = mapped_column(String(2000), server_default="")
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    pending_plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    review: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    last_concept: Mapped[str | None] = mapped_column(String(160))
    # a prebuilt pack (app/learning/packs/) the person enrolled in; custom courses have none
    source: Mapped[str] = mapped_column(String(8), server_default="custom")
    pack_id: Mapped[str | None] = mapped_column(String(64))
    pack_version: Mapped[str | None] = mapped_column(String(16))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class LearningCourseLesson(Base):
    """A lesson of a course: planned (title only) until generated, then checked; available to
    study only once `published` (validated and approved)."""

    __tablename__ = "course_lessons"
    __table_args__ = (
        CheckConstraint(_in("status", LESSON_STATUSES), name="status"),
        UniqueConstraint("course_id", "concept_id", name="uq_course_lessons_course_id_concept_id"),
        Index("ix_learning_course_lessons_course_id_position", "course_id", "position"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    course_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(f"{S}.courses.id", ondelete="CASCADE"))
    concept_id: Mapped[str] = mapped_column(String(160))
    module_key: Mapped[str] = mapped_column(String(48))
    position: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(120))
    summary: Mapped[str] = mapped_column(String(400), server_default="")
    status: Mapped[str] = mapped_column(String(12), server_default="planned")
    published: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    content: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    checks: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    extras: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    error: Mapped[str | None] = mapped_column(String(400))
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class LearningCourseJob(Base):
    """A course-building run: its steps (each with status and detail), the AI calls it made."""

    __tablename__ = "course_jobs"
    __table_args__ = (
        CheckConstraint(_in("kind", JOB_KINDS), name="kind"),
        CheckConstraint(_in("status", JOB_STATUSES), name="status"),
        Index("ix_learning_course_jobs_user_id_created_at", "user_id", "created_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    course_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{S}.courses.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(16), server_default="running")
    request: Mapped[str] = mapped_column(String(2000), server_default="")
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    error: Mapped[str | None] = mapped_column(String(400))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class LearningPath(Base):
    __tablename__ = "paths"
    __table_args__ = (Index("ix_learning_paths_user_id", "user_id"), {"schema": S})

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    title: Mapped[str] = mapped_column(String(120))
    course_ids: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()
