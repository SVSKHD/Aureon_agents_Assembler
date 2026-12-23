"""Phase 3 workstream F: runtime API control requests and retention indexes.

- `orch.control_requests`: one row per runtime control request (pause, resume, cancel,
  retry, reconcile) under the caller's `Idempotency-Key`. Unique per (user, key): a replay
  with the same request returns the run as it is now without acting again; the same key for
  a different request is a 409. Deleted with its run (FK CASCADE), so retention needs nothing
  extra. Rows hold ids, the action and a digest, never the free-text note.
- Retention indexes: `plugins.executions (finished_at)` and finished `orch.tasks
  (finished_at)`, so the batched cleanup job (app/services/runtime_retention.py) never scans
  the whole table.

Grants: same role discovery as 0041/0045. The app role gets SELECT, INSERT on the new table
(no UPDATE: rows are immutable; DELETE happens only through the FK cascade, which runs as
the table owner). The read-only role gets SELECT. DELETE on orch.tasks / task_steps /
task_events (0038, schema-wide) and on plugins.executions (0041) already exists, so the
retention job needs no new grant.

Additive: the previous image runs unchanged on this schema. Downgrade keeps the control
requests in aureon_rollback_kept; a later upgrade restores those whose run still exists (F-2).

Revision ID: 0049
Revises: 0047
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0049"
down_revision: str | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORCH = "orch"
ACTIONS = "'pause','resume','cancel','retry','reconcile'"

GRANTS = """
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'trading', 'USAGE')
  LOOP
    IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
      EXECUTE format('GRANT SELECT, INSERT ON orch.control_requests TO %I', r.rolname);
      EXECUTE format('REVOKE UPDATE, DELETE ON orch.control_requests FROM %I', r.rolname);
      EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE orch.control_requests_id_seq TO %I',
                     r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON orch.control_requests TO %I', r.rolname);
    END IF;
  END LOOP;
END $$;
"""


# Rollback keep (F-2), as in 0045: a downgrade copies the rows of the table it drops into the
# private schema aureon_rollback_kept; a later upgrade puts them back.
KEEP = "aureon_rollback_kept"


def _kept(name: str) -> bool:
    return bool(
        op.get_bind().scalar(sa.text("SELECT to_regclass(:n) IS NOT NULL"), {"n": f"{KEEP}.{name}"})
    )


def _keep_table(name: str, qualified: str) -> None:
    if not op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {qualified}")):
        return
    if _kept(name):
        raise RuntimeError(f"{KEEP}.{name} still holds rows from an earlier downgrade")
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {KEEP}")
    op.execute(f"REVOKE ALL ON SCHEMA {KEEP} FROM PUBLIC")
    op.execute(f"CREATE TABLE {KEEP}.{name} AS SELECT * FROM {qualified}")


def _restore_table(name: str, qualified: str, cols: str) -> None:
    if not _kept(name):
        return
    op.execute(
        f"INSERT INTO {qualified} ({cols}) OVERRIDING SYSTEM VALUE "
        f"SELECT {cols} FROM {KEEP}.{name} ON CONFLICT DO NOTHING"
    )
    op.execute(
        f"SELECT setval(pg_get_serial_sequence('{qualified}', 'id'), "
        f"GREATEST((SELECT max(id) FROM {qualified}), 1))"
    )
    op.execute(f"DROP TABLE {KEEP}.{name}")
    if not op.get_bind().scalar(
        sa.text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :k"),
        {"k": KEEP},
    ):  # fmt: skip
        op.execute(f"DROP SCHEMA IF EXISTS {KEEP}")


def upgrade() -> None:
    op.create_table(
        "control_requests",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("task_id", sa.Uuid(),
                  sa.ForeignKey("orch.tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("step_id", sa.Uuid()),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_orch_control_requests_key"),
        sa.CheckConstraint(f"action IN ({ACTIONS})", name="action"),
        sa.CheckConstraint("length(request_digest) = 64", name="digest_len"),
        sa.Index("ix_orch_control_requests_task", "task_id"),
        schema=ORCH,
    )  # fmt: skip
    op.create_index(
        "ix_plugin_executions_finished",
        "executions",
        ["finished_at"],
        schema="plugins",
        postgresql_where=sa.text("finished_at IS NOT NULL"),
    )
    op.create_index(
        "ix_orch_tasks_finished",
        "tasks",
        ["finished_at"],
        schema=ORCH,
        postgresql_where=sa.text("status IN ('succeeded','failed','cancelled')"),
    )
    op.execute(GRANTS)
    if _kept("orch_control_requests"):
        # task_id is ON DELETE CASCADE: requests of runs deleted meanwhile go with them.
        op.execute(
            f"DELETE FROM {KEEP}.orch_control_requests k "
            "WHERE NOT EXISTS (SELECT 1 FROM orch.tasks t WHERE t.id = k.task_id)"
        )
    _restore_table(
        "orch_control_requests", "orch.control_requests",
        "id, user_id, idempotency_key, task_id, step_id, action, request_digest, created_at",
    )  # fmt: skip


def downgrade() -> None:
    _keep_table("orch_control_requests", "orch.control_requests")
    op.drop_index("ix_orch_tasks_finished", table_name="tasks", schema=ORCH)
    op.drop_index("ix_plugin_executions_finished", table_name="executions", schema="plugins")
    op.drop_table("control_requests", schema=ORCH)
