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
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TASK_STATUS_SQL = "'queued','running','awaiting_approval','succeeded','failed','cancelled'"
STEP_STATUS_SQL = (
    "'pending','awaiting_approval','running','succeeded','failed','skipped','cancelled','uncertain'"
)


class OrchTask(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(f"status IN ({TASK_STATUS_SQL})", name="status"),
        CheckConstraint("trigger IN ('now','at')", name="trigger"),
        CheckConstraint("length(title) BETWEEN 1 AND 200", name="title_len"),
        CheckConstraint("engine IN ('sequential','graph')", name="engine"),
        CheckConstraint(
            "max_parallel IS NULL OR max_parallel BETWEEN 1 AND 16", name="max_parallel"
        ),
        UniqueConstraint("owner_user_id", "idempotency_key", name="uq_orch_tasks_owner_idem"),
        Index("ix_orch_tasks_due", "status", "paused", "next_run_at"),
        Index("ix_orch_tasks_owner_created", "owner_user_id", "created_at"),
        Index("ix_orch_tasks_correlation", "correlation_id"),
        Index("ix_orch_tasks_workflow", "workflow_id", "workflow_version"),
        # Retention (revision 0049): finished runs only.
        Index(
            "ix_orch_tasks_finished",
            "finished_at",
            postgresql_where=text("status IN ('succeeded','failed','cancelled')"),
        ),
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
    # Phase 3 (migration 0045). `graph` tasks run by dependencies with step leases
    # (app/orchestrator/graph_store.py); `sequential` is the Phase 1/2 engine, unchanged.
    engine: Mapped[str] = mapped_column(String(12), server_default=text("'sequential'"))
    max_parallel: Mapped[int | None] = mapped_column(SmallInteger)
    budget: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    budget_used: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # Runtime-enforced: no model call may happen while a step of this run executes.
    python_only: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    plan_sha256: Mapped[str | None] = mapped_column(String(64))
    cancel_reason: Mapped[str | None] = mapped_column(String(64))


class OrchStep(Base):
    __tablename__ = "task_steps"
    __table_args__ = (
        CheckConstraint(f"status IN ({STEP_STATUS_SQL})", name="status"),
        CheckConstraint("max_attempts BETWEEN 1 AND 10", name="max_attempts"),
        CheckConstraint(
            "trigger_rule IN ('all_success','none_failed','all_done')", name="trigger_rule"
        ),
        CheckConstraint("on_failure IN ('fail_run','continue')", name="on_failure"),
        CheckConstraint("(parent_step_id IS NULL) = (iteration_index IS NULL)", name="iteration"),
        Index(
            "uq_orch_task_steps_key",
            "task_id",
            "step_key",
            unique=True,
            postgresql_where=text("step_key IS NOT NULL"),
        ),
        Index(
            "ix_orch_task_steps_ready",
            "status",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_orch_task_steps_lease", "locked_until", postgresql_where=text("status = 'running'")
        ),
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
    # Phase 3 graph execution (migration 0045; docs/platform/PHASE_3_WORKFLOW_ENGINE.md).
    step_key: Mapped[str | None] = mapped_column(String(64))
    depends_on: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=text("'{}'"))
    trigger_rule: Mapped[str] = mapped_column(String(16), server_default=text("'all_success'"))
    condition: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    on_failure: Mapped[str] = mapped_column(String(16), server_default=text("'fail_run'"))
    foreach: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    parent_step_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    iteration_index: Mapped[int | None] = mapped_column(Integer)
    # Step lease. `fence` increments on every claim; a result is accepted only with the
    # fence it was claimed under (late results of an expired lease are discarded).
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fence: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checkpoint: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    checkpoint_seq: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    checkpoint_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    input_digest: Mapped[str | None] = mapped_column(String(64))
    skip_reason: Mapped[str | None] = mapped_column(String(32))
    max_backoff_seconds: Mapped[int | None] = mapped_column(Integer)


class OrchSideEffect(Base):
    """The idempotency ledger for side effects (Phase 3). One row per idempotency key: a
    retried step that finds `committed` reuses the recorded result instead of acting again;
    `uncertain` means the effect may have happened and needs reconciliation. No DELETE grant."""

    __tablename__ = "side_effects"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_side_effects_idempotency_key"),
        CheckConstraint(
            "kind IN ('artifact','internal_write','external_write','stop')", name="kind"
        ),
        CheckConstraint(
            "status IN ('pending','committed','uncertain','reconciled_done',"
            "'reconciled_not_done','aborted')",
            name="status",
        ),
        Index("ix_orch_side_effects_task", "task_id"),
        Index("ix_orch_side_effects_execution", "execution_id"),
        {"schema": "orch"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(200))
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orch.tasks.id", ondelete="SET NULL")
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    execution_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    plugin_id: Mapped[str | None] = mapped_column(String(100))
    plugin_version: Mapped[str | None] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16))
    target: Mapped[str] = mapped_column(String(300), server_default=text("''"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'pending'"))
    fence: Mapped[int | None] = mapped_column(BigInteger)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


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


class OrchWorkflowAiPolicy(Base):
    """An owner's per-workflow AI switch (Phase 5 Observatory, migration 0057). `ai_enabled =
    false` makes every NEW graph run of the workflow Python-only (`orch.tasks.python_only`),
    so the compile-time policy refuses AI plugins and `python_only_scope` blocks any model
    call. It only ever tightens: `true` (or no row) leaves the version's own setting."""

    __tablename__ = "workflow_ai_policies"
    __table_args__ = ({"schema": "orch"},)

    workflow_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("orch.workflows.id", ondelete="CASCADE"), primary_key=True
    )
    ai_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False, server_default=text("''"))
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("core.users.id", ondelete="SET NULL")
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OrchWorkflowVersion(Base):
    """An immutable workflow version: its definition pins exact plugin versions, so a run never
    switches to a newer plugin silently (trigger orch.forbid_workflow_version_mutation)."""

    __tablename__ = "workflow_versions"
    __table_args__ = (
        UniqueConstraint("workflow_id", "version", name="uq_orch_workflow_versions"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("length(sha256) = 64", name="sha_len"),
        CheckConstraint("schema_version IN (1, 2)", name="schema_version"),
        {"schema": "orch"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("orch.workflows.id", ondelete="RESTRICT"))
    version: Mapped[int] = mapped_column(Integer)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    sha256: Mapped[str] = mapped_column(String(64))
    # Phase 3: 1 = Phase 2 sequential definition, 2 = graph definition (app/workflows).
    # `plan` is the compiled, validated graph; plan_sha256 pins it.
    schema_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    plan_sha256: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
