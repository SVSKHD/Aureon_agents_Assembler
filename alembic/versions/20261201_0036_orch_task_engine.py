"""Persistent task engine: orch.tasks, orch.task_steps, orch.task_events (docs/45).

Adds one new schema and three new tables. No existing table is changed. A build that does not
know this revision never reads or writes these tables, so it keeps working.

Downgrade drops the three tables and the schema. It is refused while any task exists, so
downgrading never deletes a person's requested work or its history.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "orch"
TASK_STATUS = "'queued','running','awaiting_approval','succeeded','failed','cancelled'"
STEP_STATUS = "'pending','awaiting_approval','running','succeeded','failed','skipped','cancelled'"


def upgrade() -> None:
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")
    op.create_table(
        "tasks",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("status", sa.String(24), server_default=sa.text("'queued'"), nullable=False),
        sa.Column("trigger", sa.String(8), nullable=False),
        sa.Column("run_at", sa.DateTime(timezone=True)),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("paused", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "cancel_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("lease_owner", sa.String(64)),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["owner_user_id"], ["core.users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(f"status IN ({TASK_STATUS})", name="ck_tasks_status"),
        sa.CheckConstraint("trigger IN ('now','at')", name="ck_tasks_trigger"),
        sa.CheckConstraint("length(title) BETWEEN 1 AND 200", name="ck_tasks_title_len"),
        sa.UniqueConstraint("owner_user_id", "idempotency_key", name="uq_orch_tasks_owner_idem"),
        schema=S,
    )
    op.create_index("ix_orch_tasks_due", "tasks", ["status", "paused", "next_run_at"], schema=S)
    op.create_index(
        "ix_orch_tasks_owner_created", "tasks", ["owner_user_id", "created_at"], schema=S
    )

    op.create_table(
        "task_steps",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.SmallInteger(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("agent_id", sa.String(64), nullable=False),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column(
            "input", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("idempotent", sa.Boolean(), nullable=False),
        sa.Column("approval_required", sa.Boolean(), nullable=False),
        sa.Column("approved", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("approval_request_id", sa.Uuid()),
        sa.Column("status", sa.String(24), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempt", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("timeout_seconds", sa.SmallInteger(), nullable=False),
        sa.Column(
            "retry_backoff_seconds", sa.SmallInteger(), server_default=sa.text("30"), nullable=False
        ),
        sa.Column(
            "output", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("error_code", sa.String(64)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["task_id"], [f"{S}.tasks.id"], ondelete="CASCADE"),
        sa.CheckConstraint(f"status IN ({STEP_STATUS})", name="ck_task_steps_status"),
        sa.CheckConstraint("max_attempts BETWEEN 1 AND 5", name="ck_task_steps_max_attempts"),
        sa.CheckConstraint("timeout_seconds BETWEEN 1 AND 900", name="ck_task_steps_timeout"),
        sa.UniqueConstraint("task_id", "ordinal", name="uq_orch_task_ordinal"),
        schema=S,
    )
    op.create_index("ix_orch_task_steps_task", "task_steps", ["task_id"], schema=S)

    op.create_table(
        "task_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("step_id", sa.Uuid()),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column(
            "detail", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["task_id"], [f"{S}.tasks.id"], ondelete="CASCADE"),
        schema=S,
    )
    op.create_index("ix_orch_task_events_task", "task_events", ["task_id", "id"], schema=S)


def downgrade() -> None:
    bind = op.get_bind()
    # S is a module constant, not input.
    rows = bind.scalar(sa.text(f"SELECT count(*) FROM {S}.tasks"))  # noqa: S608
    if rows:
        raise RuntimeError(
            f"refusing to drop orch tasks: {rows} task(s) exist; cancel or archive them first"
        )
    op.drop_table("task_events", schema=S)
    op.drop_table("task_steps", schema=S)
    op.drop_table("tasks", schema=S)
    op.execute(f"DROP SCHEMA IF EXISTS {S}")
