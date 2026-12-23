"""orch.tasks, orch.task_steps, orch.task_events: the persistent task engine (docs/45).

A task is one user's request for work that outlives the browser. Its steps run in order.
Events are an append-only history; they never hold the instruction text, only ids and codes.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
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

TASK_STATUS_SQL = "'queued','running','awaiting_approval','succeeded','failed','cancelled'"
STEP_STATUS_SQL = (
    "'pending','awaiting_approval','running','succeeded','failed','skipped','cancelled'"
)


class OrchTask(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(f"status IN ({TASK_STATUS_SQL})", name="status"),
        CheckConstraint("trigger IN ('now','at')", name="trigger"),
        CheckConstraint("length(title) BETWEEN 1 AND 200", name="title_len"),
        UniqueConstraint("owner_user_id", "idempotency_key", name="uq_orch_tasks_owner_idem"),
        Index("ix_orch_tasks_due", "status", "paused", "next_run_at"),
        Index("ix_orch_tasks_owner_created", "owner_user_id", "created_at"),
        Index("ix_orch_tasks_correlation", "correlation_id"),
        Index("ix_orch_tasks_workflow", "workflow_id", "workflow_version"),
        {"schema": "orch"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("core.users.id", ondelete="CASCADE")
    )
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'queued'"))
    trigger: Mapped[str] = mapped_column(String(8))
    run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # Lease: the worker that holds the task while it runs one step.
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Phase 2 tracing (migration 0042): the workflow version this run executes (NULL for an
    # ad-hoc task) and the correlation id every record of the run carries.
    workflow_id: Mapped[str | None] = mapped_column(String(100))
    workflow_version: Mapped[int | None] = mapped_column(Integer)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class OrchStep(Base):
    __tablename__ = "task_steps"
    __table_args__ = (
        CheckConstraint(f"status IN ({STEP_STATUS_SQL})", name="status"),
        CheckConstraint("max_attempts BETWEEN 1 AND 5", name="max_attempts"),
        CheckConstraint("timeout_seconds BETWEEN 1 AND 900", name="timeout"),
        UniqueConstraint("task_id", "ordinal", name="uq_orch_task_ordinal"),
        Index("ix_orch_task_steps_task", "task_id"),
        {"schema": "orch"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orch.tasks.id", ondelete="CASCADE"))
    ordinal: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(100))
    agent_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(100))
    input: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    idempotent: Mapped[bool] = mapped_column(Boolean)
    approval_required: Mapped[bool] = mapped_column(Boolean)
    # Set once the approval for this step reached quorum. A step never runs without it.
    approved: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(24), server_default=text("'pending'"))
    attempt: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    timeout_seconds: Mapped[int] = mapped_column(SmallInteger)
    retry_backoff_seconds: Mapped[int] = mapped_column(SmallInteger, server_default=text("30"))
    output: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    error_code: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Phase 2: the exact plugin version a plugin step runs (pinned at task creation).
    plugin_id: Mapped[str | None] = mapped_column(String(100))
    plugin_version: Mapped[str | None] = mapped_column(String(32))


class OrchEvent(Base):
    __tablename__ = "task_events"
    __table_args__ = (
        Index("ix_orch_task_events_task", "task_id", "id"),
        Index("ix_orch_task_events_correlation", "correlation_id", "id"),
        Index("ix_orch_task_events_execution", "execution_id"),
        UniqueConstraint("event_uuid", name="uq_orch_task_events_event_uuid"),
        {"schema": "orch"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orch.tasks.id", ondelete="CASCADE"))
    step_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    event: Mapped[str] = mapped_column(String(40))
    actor: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Phase 2 trace fields (migration 0042). event_uuid is the stable trace event id;
    # parent_event_uuid links an event to the one that caused it.
    event_uuid: Mapped[uuid.UUID] = mapped_column(Uuid, server_default=text("gen_random_uuid()"))
    parent_event_uuid: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    execution_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    plugin_id: Mapped[str | None] = mapped_column(String(100))
    plugin_version: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str | None] = mapped_column(String(24))
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class OrchWorkflow(Base):
    """A named workflow (Phase 2 minimal: sequential plugin steps). Phase 3 adds the compiler,
    DAG edges and approval of versions on these same tables."""

    __tablename__ = "workflows"
    __table_args__ = (
        CheckConstraint("id ~ '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*){0,4}$'", name="id_format"),
        {"schema": "orch"},
    )

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(String(2000), server_default=text("''"))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OrchWorkflowVersion(Base):
    """An immutable workflow version: its definition pins exact plugin versions, so a run never
    switches to a newer plugin silently (trigger orch.forbid_workflow_version_mutation)."""

    __tablename__ = "workflow_versions"
    __table_args__ = (
        UniqueConstraint("workflow_id", "version", name="uq_orch_workflow_versions"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("length(sha256) = 64", name="sha_len"),
        {"schema": "orch"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("orch.workflows.id", ondelete="RESTRICT"))
    version: Mapped[int] = mapped_column(Integer)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    sha256: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
