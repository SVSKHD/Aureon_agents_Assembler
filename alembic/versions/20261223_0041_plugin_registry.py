"""Plugin registry and durable plugin executions (Phase 2, docs/platform/PLUGIN_REGISTRY.md).

New schema `plugins`:

- `plugins.plugins`: one row per plugin id (identity, category, capability tags).
- `plugins.plugin_versions`: immutable versions. A trigger refuses any UPDATE of the
  checksum, schemas or declared behaviour; only lifecycle columns and test evidence change.
  DELETE is refused too: versions are history.
- `plugins.executions`: one row per execution attempt, unique idempotency key, FK RESTRICT to
  the exact version (so history survives revoke), SET NULL to the orch run.

Grants follow 0038 (app roles get SELECT/INSERT/UPDATE, plus DELETE on plugins.executions
only, for retention; read-only roles SELECT). Additive: no existing table
changes, so the previous image runs unchanged on this schema.

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "plugins"
LIFECYCLE = "'draft','validated','approved','active','disabled','deprecated','revoked'"
CATEGORY = (
    "'ingestion','transformation','analysis','text','reporting','research','integration','control'"
)

IMMUTABLE_COLS = (
    "plugin_id, version, checksum, input_schema, output_schema, config_schema, determinism, "
    "idempotent, retry_eligible, side_effect, execution_mode, timeout_seconds, limits, "
    "permissions, network, filesystem, secret_refs, approval_required, trust, creation_method, "
    "source_ref, wraps, dependencies, ai_usage, replaces_ai_purpose, created_at"
)

TRIGGER = f"""
CREATE OR REPLACE FUNCTION plugins.forbid_version_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'plugin versions are immutable history (delete refused)'
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF ({", ".join("OLD." + c.strip() for c in IMMUTABLE_COLS.split(","))})
     IS DISTINCT FROM
     ({", ".join("NEW." + c.strip() for c in IMMUTABLE_COLS.split(","))}) THEN
    RAISE EXCEPTION 'plugin version %@% is immutable', OLD.plugin_id, OLD.version
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF OLD.lifecycle = 'revoked' AND NEW.lifecycle <> 'revoked' THEN
    RAISE EXCEPTION 'plugin version %@% is revoked', OLD.plugin_id, OLD.version
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$;
"""
TRIGGER_CREATE = """
CREATE TRIGGER plugin_versions_immutable
  BEFORE UPDATE OR DELETE ON plugins.plugin_versions
  FOR EACH ROW EXECUTE FUNCTION plugins.forbid_version_mutation();
"""

GRANTS = """
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'trading', 'USAGE')
  LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA plugins TO %I', r.rolname);
    IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
      EXECUTE format('GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA plugins TO %I',
                     r.rolname);
      -- Retention (executor.purge_old_executions) deletes old executions; the registry
      -- tables are never deleted from.
      EXECUTE format('GRANT DELETE ON plugins.executions TO %I', r.rolname);
      EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA plugins TO %I', r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA plugins TO %I', r.rolname);
    END IF;
  END LOOP;
END $$;
"""


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS plugins")
    op.create_table(
        "plugins",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(24), nullable=False),
        sa.Column("capabilities", pg.ARRAY(sa.String(80)), nullable=False),
        sa.Column("tags", pg.ARRAY(sa.String(40)), nullable=False, server_default="{}"),
        sa.Column("author", sa.String(120), nullable=False),
        sa.Column("creation_method", sa.String(16), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(f"category IN ({CATEGORY})", name="category"),
        sa.CheckConstraint(
            "creation_method IN ('builtin','imported','ai_generated')",
            name="creation_method",
        ),
        schema=S,
    )
    op.create_index(
        "ix_plugins_capabilities", "plugins", ["capabilities"], schema=S, postgresql_using="gin"
    )
    op.create_table(
        "plugin_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "plugin_id",
            sa.String(100),
            sa.ForeignKey("plugins.plugins.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("input_schema", pg.JSONB(), nullable=False),
        sa.Column("output_schema", pg.JSONB(), nullable=False),
        sa.Column("config_schema", pg.JSONB(), nullable=False),
        sa.Column("determinism", sa.String(16), nullable=False),
        sa.Column("idempotent", sa.Boolean(), nullable=False),
        sa.Column("retry_eligible", sa.Boolean(), nullable=False),
        sa.Column("side_effect", sa.String(16), nullable=False),
        sa.Column("execution_mode", sa.String(8), nullable=False),
        sa.Column("timeout_seconds", sa.SmallInteger(), nullable=False),
        sa.Column("limits", pg.JSONB(), nullable=False),
        sa.Column("permissions", pg.ARRAY(sa.String(64)), nullable=False, server_default="{}"),
        sa.Column("network", sa.String(16), nullable=False),
        sa.Column("filesystem", sa.String(16), nullable=False),
        sa.Column("secret_refs", pg.ARRAY(sa.String(64)), nullable=False, server_default="{}"),
        sa.Column("approval_required", sa.Boolean(), nullable=False),
        sa.Column("trust", sa.String(16), nullable=False),
        sa.Column("creation_method", sa.String(16), nullable=False),
        sa.Column("source_ref", sa.String(300), nullable=False),
        sa.Column("wraps", sa.String(300)),
        sa.Column(
            "dependencies", pg.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("test_refs", pg.ARRAY(sa.String(300)), nullable=False, server_default="{}"),
        sa.Column("ai_usage", sa.String(8), nullable=False),
        sa.Column("replaces_ai_purpose", sa.String(40)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("lifecycle", sa.String(16), nullable=False, server_default="draft"),
        sa.Column(
            "lifecycle_changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("lifecycle_changed_by", sa.String(64), nullable=False, server_default="system"),
        sa.Column("lifecycle_reason", sa.String(300)),
        sa.Column(
            "test_evidence", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.UniqueConstraint("plugin_id", "version", name="uq_plugin_versions_plugin_version"),
        sa.CheckConstraint(f"lifecycle IN ({LIFECYCLE})", name="lifecycle"),
        sa.CheckConstraint("length(checksum) = 64", name="checksum_len"),
        sa.CheckConstraint(
            "determinism IN ('deterministic','nondeterministic')", name="determinism"
        ),
        sa.CheckConstraint(
            "side_effect IN ('none','artifact','internal_write','external_write')",
            name="side_effect",
        ),
        sa.CheckConstraint(
            "execution_mode IN ('inproc','worker','sandbox')", name="execution_mode"
        ),
        sa.CheckConstraint("trust IN ('builtin','reviewed','untrusted')", name="trust"),
        sa.CheckConstraint("ai_usage IN ('none','optional','required')", name="ai_usage"),
        sa.CheckConstraint("timeout_seconds BETWEEN 1 AND 900", name="timeout"),
        schema=S,
    )
    op.create_index("ix_plugin_versions_lifecycle", "plugin_versions", ["lifecycle"], schema=S)
    op.execute(TRIGGER)
    op.execute(TRIGGER_CREATE)
    op.create_table(
        "executions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("correlation_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_id", sa.String(100)),
        sa.Column("workflow_version", sa.Integer()),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("orch.tasks.id", ondelete="SET NULL")),
        sa.Column("step_id", sa.Uuid()),
        sa.Column("plugin_id", sa.String(100), nullable=False),
        sa.Column("plugin_version", sa.String(32), nullable=False),
        sa.Column("user_id", sa.Uuid()),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("attempt", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("input_refs", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "input_preview", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("config", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("output", pg.JSONB()),
        sa.Column("output_digest", sa.String(64)),
        sa.Column("output_bytes", sa.Integer()),
        sa.Column("artifact_refs", pg.ARRAY(sa.String(200)), nullable=False, server_default="{}"),
        sa.Column(
            "side_effects", pg.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("error_class", sa.String(32)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.String(300)),
        sa.Column("retry_eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("resource", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("python_only", sa.Boolean()),
        sa.Column("ai_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("duration_ms", sa.Integer()),
        sa.CheckConstraint(
            "status IN ('running','succeeded','failed','timed_out','refused')",
            name="status",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_plugin_executions_idempotency_key"),
        sa.ForeignKeyConstraint(
            ["plugin_id", "plugin_version"],
            ["plugins.plugin_versions.plugin_id", "plugins.plugin_versions.version"],
            ondelete="RESTRICT",
            name="fk_plugin_executions_version",
        ),
        schema=S,
    )
    op.create_index("ix_plugin_executions_correlation", "executions", ["correlation_id"], schema=S)
    op.create_index("ix_plugin_executions_run", "executions", ["run_id"], schema=S)
    op.create_index(
        "ix_plugin_executions_plugin_started", "executions", ["plugin_id", "started_at"], schema=S
    )
    op.create_index(
        "ix_plugin_executions_workflow", "executions", ["workflow_id", "workflow_version"], schema=S
    )
    op.execute(GRANTS)


def downgrade() -> None:
    op.drop_table("executions", schema=S)
    op.execute("DROP TRIGGER IF EXISTS plugin_versions_immutable ON plugins.plugin_versions")
    op.execute("DROP FUNCTION IF EXISTS plugins.forbid_version_mutation()")
    op.drop_table("plugin_versions", schema=S)
    op.drop_table("plugins", schema=S)
    op.execute("DROP SCHEMA IF EXISTS plugins")
