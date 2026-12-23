"""Durable execution tracing on the existing orch engine + minimal workflow versions (Phase 2,
docs/platform/EXECUTION_TRACING.md).

- `orch.tasks` + workflow_id, workflow_version, correlation_id (NULL for ad-hoc tasks).
- `orch.task_steps` + plugin_id, plugin_version (the exact pinned version of a plugin step).
- `orch.task_events` + event_uuid (stable trace event id, unique), parent_event_uuid,
  correlation_id, execution_id, plugin_id, plugin_version, status, duration_ms.
- `orch.workflows`, `orch.workflow_versions`: immutable versions (trigger), definitions pin
  exact plugin versions. Phase 3 extends these tables (compiler, DAG); it does not replace them.

Additive and nullable (event_uuid has a server default), so the previous image keeps writing
events unchanged.

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "orch"

WF_TRIGGER = """
CREATE OR REPLACE FUNCTION orch.forbid_workflow_version_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'workflow versions are immutable (% refused)', TG_OP
    USING ERRCODE = 'restrict_violation';
END $$;
"""
WF_TRIGGER_CREATE = """
CREATE TRIGGER workflow_versions_immutable
  BEFORE UPDATE OR DELETE ON orch.workflow_versions
  FOR EACH ROW EXECUTE FUNCTION orch.forbid_workflow_version_mutation();
"""


def upgrade() -> None:
    op.add_column("tasks", sa.Column("workflow_id", sa.String(100)), schema=S)
    op.add_column("tasks", sa.Column("workflow_version", sa.Integer()), schema=S)
    op.add_column("tasks", sa.Column("correlation_id", sa.Uuid()), schema=S)
    op.create_index("ix_orch_tasks_correlation", "tasks", ["correlation_id"], schema=S)
    op.create_index(
        "ix_orch_tasks_workflow", "tasks", ["workflow_id", "workflow_version"], schema=S
    )

    op.add_column("task_steps", sa.Column("plugin_id", sa.String(100)), schema=S)
    op.add_column("task_steps", sa.Column("plugin_version", sa.String(32)), schema=S)

    op.add_column(
        "task_events",
        sa.Column(
            "event_uuid", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")
        ),
        schema=S,
    )
    op.create_unique_constraint(
        "uq_orch_task_events_event_uuid", "task_events", ["event_uuid"], schema=S
    )
    for name, typ in (
        ("parent_event_uuid", sa.Uuid()),
        ("correlation_id", sa.Uuid()),
        ("execution_id", sa.Uuid()),
        ("plugin_id", sa.String(100)),
        ("plugin_version", sa.String(32)),
        ("status", sa.String(24)),
        ("duration_ms", sa.Integer()),
    ):
        op.add_column("task_events", sa.Column(name, typ), schema=S)
    op.create_index(
        "ix_orch_task_events_correlation", "task_events", ["correlation_id", "id"], schema=S
    )
    op.create_index("ix_orch_task_events_execution", "task_events", ["execution_id"], schema=S)

    op.create_table(
        "workflows",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.String(2000), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("id ~ '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*){0,4}$'", name="id_format"),
        schema=S,
    )
    op.create_table(
        "workflow_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.String(100),
            sa.ForeignKey("orch.workflows.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("definition", pg.JSONB(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("workflow_id", "version", name="uq_orch_workflow_versions"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint("length(sha256) = 64", name="sha_len"),
        schema=S,
    )
    op.execute(WF_TRIGGER)
    op.execute(WF_TRIGGER_CREATE)
    # 0038's default privileges cover new tables in `orch` where roles.sql ran; repeat the
    # explicit grant for databases where only the migrator's defaults exist.
    op.execute(
        """
        DO $$ DECLARE r record; BEGIN
          FOR r IN SELECT rolname FROM pg_roles
            WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
              AND has_schema_privilege(oid, 'orch', 'USAGE')
          LOOP
            IF has_table_privilege(r.rolname, 'orch.tasks', 'INSERT') THEN
              EXECUTE format('GRANT SELECT, INSERT ON orch.workflows, orch.workflow_versions '
                             'TO %I', r.rolname);
              -- workflows.create_version updates a workflow's title/description; versions
              -- stay insert-only (and the trigger refuses changes anyway)
              EXECUTE format('GRANT UPDATE ON orch.workflows TO %I', r.rolname);
            ELSIF has_table_privilege(r.rolname, 'orch.tasks', 'SELECT') THEN
              EXECUTE format('GRANT SELECT ON orch.workflows, orch.workflow_versions '
                             'TO %I', r.rolname);
            END IF;
          END LOOP;
        END $$;
        """
    )


def downgrade() -> None:
    op.drop_table("workflow_versions", schema=S)
    op.execute("DROP FUNCTION IF EXISTS orch.forbid_workflow_version_mutation()")
    op.drop_table("workflows", schema=S)
    op.drop_index("ix_orch_task_events_execution", table_name="task_events", schema=S)
    op.drop_index("ix_orch_task_events_correlation", table_name="task_events", schema=S)
    for name in (
        "duration_ms", "status", "plugin_version", "plugin_id", "execution_id",
        "correlation_id", "parent_event_uuid",
    ):  # fmt: skip
        op.drop_column("task_events", name, schema=S)
    op.drop_constraint("uq_orch_task_events_event_uuid", "task_events", schema=S)
    op.drop_column("task_events", "event_uuid", schema=S)
    op.drop_column("task_steps", "plugin_version", schema=S)
    op.drop_column("task_steps", "plugin_id", schema=S)
    op.drop_index("ix_orch_tasks_workflow", table_name="tasks", schema=S)
    op.drop_index("ix_orch_tasks_correlation", table_name="tasks", schema=S)
    op.drop_column("tasks", "correlation_id", schema=S)
    op.drop_column("tasks", "workflow_version", schema=S)
    op.drop_column("tasks", "workflow_id", schema=S)
