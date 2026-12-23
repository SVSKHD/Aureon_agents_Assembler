"""Phase 3 runtime foundation: graph execution, step leases with fencing, checkpoints, the
side-effect ledger, the plugin approval lifecycle, sandbox artifacts and execution resource
accounting (docs/platform/PHASE_3_CONTRACTS.md, PHASE_3_WORKFLOW_ENGINE.md,
PHASE_3_SANDBOX_ARCHITECTURE.md).

Additive. Every new column is nullable or has a server default, so the Phase 2 image keeps
working on this schema (it never reads or writes the new columns; legacy tasks keep
`engine='sequential'`). New enum values only widen CHECK constraints.

- orch.tasks: engine (sequential | graph), max_parallel, budget / budget_used, python_only,
  plan_sha256, cancel_reason.
- orch.task_steps: step_key (unique per task), depends_on, trigger_rule, condition,
  on_failure, foreach / parent_step_id / iteration_index (bounded expansion), a step lease
  (lease_owner, locked_until, fence, heartbeat_at), ready_at / next_attempt_at, checkpoint,
  input_digest, skip_reason, max_backoff_seconds; status 'uncertain'; max_attempts up to 10.
- orch.workflow_versions: schema_version, plan, plan_sha256 (DDL only: rows stay immutable).
- orch.side_effects: the idempotency ledger for side effects (no DELETE for the app role).
- plugins.plugin_versions: lifecycle 'pending_approval'; side_effect 'stop'; closure_checksum
  (set once), artifact_sha256, lockfile_sha256, sandbox_image, policy, approval_request_id.
  The immutability trigger now also covers the new definition columns.
- plugins.artifacts: immutable content-addressed bundles of sandbox plugins.
- plugins.executions: status 'cancelled'; isolation, worker_id, sandbox_id, fence, queued_at,
  queue_ms, cpu_ms, peak_memory_bytes, resource_source, policy_digest, policy_violations,
  artifact_sha256.

Downgrade maps the new enum values back onto Phase 2 ones (pending_approval -> validated,
uncertain -> failed, stop -> external_write, cancelled -> failed) before narrowing the CHECKs.

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision: str = "0045"
down_revision: str | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORCH = "orch"
PLG = "plugins"

STEP_STATUS_OLD = "'pending','awaiting_approval','running','succeeded','failed','skipped','cancelled'"
STEP_STATUS_NEW = STEP_STATUS_OLD + ",'uncertain'"
LIFECYCLE_OLD = "'draft','validated','approved','active','disabled','deprecated','revoked'"
LIFECYCLE_NEW = LIFECYCLE_OLD + ",'pending_approval'"
SIDE_EFFECT_OLD = "'none','artifact','internal_write','external_write'"
SIDE_EFFECT_NEW = SIDE_EFFECT_OLD + ",'stop'"
EXEC_STATUS_OLD = "'running','succeeded','failed','timed_out','refused'"
EXEC_STATUS_NEW = EXEC_STATUS_OLD + ",'cancelled'"

# Phase 2 immutable columns (0041) + the Phase 3 definition columns. closure_checksum is
# handled separately: NULL -> value once (first sync after this upgrade), then immutable.
IMMUTABLE_OLD = (
    "plugin_id, version, checksum, input_schema, output_schema, config_schema, determinism, "
    "idempotent, retry_eligible, side_effect, execution_mode, timeout_seconds, limits, "
    "permissions, network, filesystem, secret_refs, approval_required, trust, creation_method, "
    "source_ref, wraps, dependencies, ai_usage, replaces_ai_purpose, created_at"
)
IMMUTABLE_NEW = IMMUTABLE_OLD + ", artifact_sha256, lockfile_sha256, sandbox_image, policy"


def _cols(prefix: str, cols: str) -> str:
    return ", ".join(f"{prefix}.{c.strip()}" for c in cols.split(","))


def _version_trigger(cols: str, *, closure: bool) -> str:
    closure_rule = (
        """
  IF OLD.closure_checksum IS NOT NULL
     AND NEW.closure_checksum IS DISTINCT FROM OLD.closure_checksum THEN
    RAISE EXCEPTION 'plugin version %@% closure checksum is immutable', OLD.plugin_id, OLD.version
      USING ERRCODE = 'restrict_violation';
  END IF;"""
        if closure
        else ""
    )
    return f"""
CREATE OR REPLACE FUNCTION plugins.forbid_version_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'plugin versions are immutable history (delete refused)'
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF ({_cols("OLD", cols)}) IS DISTINCT FROM ({_cols("NEW", cols)}) THEN
    RAISE EXCEPTION 'plugin version %@% is immutable', OLD.plugin_id, OLD.version
      USING ERRCODE = 'restrict_violation';
  END IF;{closure_rule}
  IF OLD.lifecycle = 'revoked' AND NEW.lifecycle <> 'revoked' THEN
    RAISE EXCEPTION 'plugin version %@% is revoked', OLD.plugin_id, OLD.version
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END $$;
"""


ARTIFACT_TRIGGER = """
CREATE OR REPLACE FUNCTION plugins.forbid_artifact_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'plugin artifacts are immutable (% refused)', TG_OP
    USING ERRCODE = 'restrict_violation';
END $$;
"""

# Same role discovery as 0041/0042: the app role holds INSERT on trading.trading_signals,
# the read-only role SELECT only.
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
      EXECUTE format('GRANT SELECT, INSERT, UPDATE ON orch.side_effects TO %I', r.rolname);
      EXECUTE format('REVOKE DELETE ON orch.side_effects FROM %I', r.rolname);
      EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE orch.side_effects_id_seq TO %I',
                     r.rolname);
      EXECUTE format('GRANT SELECT, INSERT ON plugins.artifacts TO %I', r.rolname);
      EXECUTE format('REVOKE UPDATE, DELETE ON plugins.artifacts FROM %I', r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON orch.side_effects, plugins.artifacts TO %I', r.rolname);
    END IF;
  END LOOP;
END $$;
"""


# orch.tasks/task_steps checks from 0036 carry doubled names (the explicit name went through
# the naming convention again): ck_task_steps_ck_task_steps_status. Production has the same.
LEGACY_NAMES = {
    ("task_steps", "status"): "ck_task_steps_ck_task_steps_status",
    ("task_steps", "max_attempts"): "ck_task_steps_ck_task_steps_max_attempts",
}


def _swap_check(table: str, schema: str, name: str, expr: str, *, restore: bool = False) -> None:
    """Replace a CHECK. Upgrade drops the legacy name and creates the clean one
    (ck_<table>_<name>); downgrade (restore=True) does the reverse."""
    clean = f"ck_{table}_{name}"
    legacy = LEGACY_NAMES.get((table, name), clean)
    old, new = (clean, legacy) if restore else (legacy, clean)
    op.drop_constraint(op.f(old), table, schema=schema, type_="check")
    op.create_check_constraint(op.f(new), table, expr, schema=schema)


def upgrade() -> None:
    # --- orch.tasks -------------------------------------------------------------------------
    t = "tasks"
    op.add_column(t, sa.Column("engine", sa.String(12), nullable=False,
                               server_default="sequential"), schema=ORCH)  # fmt: skip
    op.add_column(t, sa.Column("max_parallel", sa.SmallInteger()), schema=ORCH)
    op.add_column(t, sa.Column("budget", pg.JSONB(), nullable=False,
                               server_default=sa.text("'{}'::jsonb")), schema=ORCH)  # fmt: skip
    op.add_column(t, sa.Column("budget_used", pg.JSONB(), nullable=False,
                               server_default=sa.text("'{}'::jsonb")), schema=ORCH)  # fmt: skip
    op.add_column(t, sa.Column("python_only", sa.Boolean(), nullable=False,
                               server_default=sa.false()), schema=ORCH)  # fmt: skip
    op.add_column(t, sa.Column("plan_sha256", sa.String(64)), schema=ORCH)
    op.add_column(t, sa.Column("cancel_reason", sa.String(64)), schema=ORCH)
    op.create_check_constraint("engine", t, "engine IN ('sequential','graph')", schema=ORCH)
    op.create_check_constraint(
        "max_parallel", t, "max_parallel IS NULL OR max_parallel BETWEEN 1 AND 16", schema=ORCH
    )

    # --- orch.task_steps --------------------------------------------------------------------
    s = "task_steps"
    for col in (
        sa.Column("step_key", sa.String(64)),
        sa.Column("depends_on", pg.ARRAY(sa.String(64)), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column("trigger_rule", sa.String(16), nullable=False, server_default="all_success"),
        sa.Column("condition", pg.JSONB()),
        sa.Column("on_failure", sa.String(16), nullable=False, server_default="fail_run"),
        sa.Column("foreach", pg.JSONB()),
        sa.Column("parent_step_id", sa.Uuid()),
        sa.Column("iteration_index", sa.Integer()),
        sa.Column("lease_owner", sa.String(64)),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("fence", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("ready_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("checkpoint", pg.JSONB()),
        sa.Column("checkpoint_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("checkpoint_at", sa.DateTime(timezone=True)),
        sa.Column("input_digest", sa.String(64)),
        sa.Column("skip_reason", sa.String(32)),
        sa.Column("max_backoff_seconds", sa.Integer()),
    ):  # fmt: skip
        op.add_column(s, col, schema=ORCH)
    _swap_check(s, ORCH, "status", f"status IN ({STEP_STATUS_NEW})")
    _swap_check(s, ORCH, "max_attempts", "max_attempts BETWEEN 1 AND 10")
    op.create_check_constraint(
        "trigger_rule", s, "trigger_rule IN ('all_success','none_failed','all_done')", schema=ORCH
    )
    op.create_check_constraint(
        "on_failure", s, "on_failure IN ('fail_run','continue')", schema=ORCH
    )
    op.create_check_constraint(
        "iteration", s,
        "(parent_step_id IS NULL) = (iteration_index IS NULL)", schema=ORCH,
    )  # fmt: skip
    op.create_index(
        "uq_orch_task_steps_key", s, ["task_id", "step_key"], unique=True, schema=ORCH,
        postgresql_where=sa.text("step_key IS NOT NULL"),
    )  # fmt: skip
    # The graph claim query: runnable steps of graph tasks.
    op.create_index(
        "ix_orch_task_steps_ready", s, ["status", "next_attempt_at"], schema=ORCH,
        postgresql_where=sa.text("status = 'pending'"),
    )  # fmt: skip
    op.create_index(
        "ix_orch_task_steps_lease", s, ["locked_until"], schema=ORCH,
        postgresql_where=sa.text("status = 'running'"),
    )  # fmt: skip

    # --- orch.workflow_versions (DDL only; the rows stay immutable) -------------------------
    w = "workflow_versions"
    op.add_column(w, sa.Column("schema_version", sa.SmallInteger(), nullable=False,
                               server_default="1"), schema=ORCH)  # fmt: skip
    op.add_column(w, sa.Column("plan", pg.JSONB()), schema=ORCH)
    op.add_column(w, sa.Column("plan_sha256", sa.String(64)), schema=ORCH)
    op.create_check_constraint("schema_version", w, "schema_version IN (1, 2)", schema=ORCH)

    # --- orch.side_effects: the idempotency ledger ------------------------------------------
    op.create_table(
        "side_effects",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("task_id", sa.Uuid(),
                  sa.ForeignKey("orch.tasks.id", ondelete="SET NULL")),
        sa.Column("step_id", sa.Uuid()),
        sa.Column("execution_id", sa.Uuid()),
        sa.Column("plugin_id", sa.String(100)),
        sa.Column("plugin_version", sa.String(32)),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("target", sa.String(300), nullable=False, server_default=""),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("fence", sa.BigInteger()),
        sa.Column("result", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_side_effects_idempotency_key"),
        sa.CheckConstraint(
            "kind IN ('artifact','internal_write','external_write','stop')", name="kind"
        ),
        sa.CheckConstraint(
            "status IN ('pending','committed','uncertain','reconciled_done',"
            "'reconciled_not_done','aborted')",
            name="status",
        ),
        sa.Index("ix_orch_side_effects_task", "task_id"),
        sa.Index("ix_orch_side_effects_execution", "execution_id"),
        schema=ORCH,
    )  # fmt: skip

    # --- plugins.plugin_versions ------------------------------------------------------------
    v = "plugin_versions"
    for col in (
        sa.Column("closure_checksum", sa.String(64)),
        sa.Column("artifact_sha256", sa.String(64)),
        sa.Column("lockfile_sha256", sa.String(64)),
        sa.Column("sandbox_image", sa.String(200)),
        sa.Column("policy", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("approval_request_id", sa.Uuid()),
    ):  # fmt: skip
        op.add_column(v, col, schema=PLG)
    _swap_check(v, PLG, "lifecycle", f"lifecycle IN ({LIFECYCLE_NEW})")
    _swap_check(v, PLG, "side_effect", f"side_effect IN ({SIDE_EFFECT_NEW})")
    op.create_check_constraint(
        "sandbox_artifact", v,
        "execution_mode <> 'sandbox' OR creation_method = 'builtin' OR artifact_sha256 IS NOT NULL",
        schema=PLG,
    )  # fmt: skip
    op.execute(_version_trigger(IMMUTABLE_NEW, closure=True))

    # --- plugins.artifacts ------------------------------------------------------------------
    op.create_table(
        "artifacts",
        sa.Column("sha256", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False, server_default="bundle"),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("manifest", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("length(sha256) = 64", name="sha_len"),
        sa.CheckConstraint("kind IN ('bundle')", name="kind"),
        sa.CheckConstraint("size_bytes BETWEEN 1 AND 2097152", name="size"),
        sa.CheckConstraint("octet_length(content) = size_bytes", name="size_matches"),
        schema=PLG,
    )  # fmt: skip
    op.execute(ARTIFACT_TRIGGER)
    op.execute(
        "CREATE TRIGGER artifacts_immutable BEFORE UPDATE OR DELETE ON plugins.artifacts "
        "FOR EACH ROW EXECUTE FUNCTION plugins.forbid_artifact_mutation()"
    )

    # --- plugins.executions -----------------------------------------------------------------
    e = "executions"
    for col in (
        sa.Column("isolation", sa.String(16)),
        sa.Column("worker_id", sa.String(64)),
        sa.Column("sandbox_id", sa.String(80)),
        sa.Column("fence", sa.BigInteger()),
        sa.Column("queued_at", sa.DateTime(timezone=True)),
        sa.Column("queue_ms", sa.Integer()),
        sa.Column("cpu_ms", sa.Integer()),
        sa.Column("peak_memory_bytes", sa.BigInteger()),
        sa.Column("resource_source", sa.String(16)),
        sa.Column("policy_digest", sa.String(64)),
        sa.Column("policy_violations", pg.JSONB(), nullable=False,
                  server_default=sa.text("'[]'::jsonb")),
        sa.Column("artifact_sha256", sa.String(64)),
    ):  # fmt: skip
        op.add_column(e, col, schema=PLG)
    _swap_check(e, PLG, "status", f"status IN ({EXEC_STATUS_NEW})")
    op.create_check_constraint(
        "isolation", e,
        "isolation IS NULL OR isolation IN ('inproc','runc_hardened','runsc')", schema=PLG,
    )  # fmt: skip
    op.create_check_constraint(
        "resource_source", e,
        "resource_source IS NULL OR resource_source IN ('rusage','cgroup','unknown')", schema=PLG,
    )  # fmt: skip

    op.execute(GRANTS)


def downgrade() -> None:
    e = "executions"
    op.execute("UPDATE plugins.executions SET status = 'failed' WHERE status = 'cancelled'")
    op.drop_constraint(op.f("ck_executions_resource_source"), e, schema=PLG, type_="check")
    op.drop_constraint(op.f("ck_executions_isolation"), e, schema=PLG, type_="check")
    _swap_check(e, PLG, "status", f"status IN ({EXEC_STATUS_OLD})", restore=True)
    for name in (
        "artifact_sha256", "policy_violations", "policy_digest", "resource_source",
        "peak_memory_bytes", "cpu_ms", "queue_ms", "queued_at", "fence", "sandbox_id",
        "worker_id", "isolation",
    ):  # fmt: skip
        op.drop_column(e, name, schema=PLG)

    op.execute("DROP TABLE plugins.artifacts")
    op.execute("DROP FUNCTION IF EXISTS plugins.forbid_artifact_mutation()")

    v = "plugin_versions"
    # Restore the Phase 2 trigger first: the mappings below must not trip the new one, and the
    # Phase 2 trigger ignores these columns.
    op.execute(_version_trigger(IMMUTABLE_OLD, closure=False))
    op.execute("ALTER TABLE plugins.plugin_versions DISABLE TRIGGER plugin_versions_immutable")
    op.execute(
        "UPDATE plugins.plugin_versions SET lifecycle = 'validated' "
        "WHERE lifecycle = 'pending_approval'"
    )
    op.execute(
        "UPDATE plugins.plugin_versions SET side_effect = 'external_write' "
        "WHERE side_effect = 'stop'"
    )
    op.execute("ALTER TABLE plugins.plugin_versions ENABLE TRIGGER plugin_versions_immutable")
    op.drop_constraint(op.f("ck_plugin_versions_sandbox_artifact"), v, schema=PLG, type_="check")
    _swap_check(v, PLG, "side_effect", f"side_effect IN ({SIDE_EFFECT_OLD})", restore=True)
    _swap_check(v, PLG, "lifecycle", f"lifecycle IN ({LIFECYCLE_OLD})", restore=True)
    for name in (
        "approval_request_id", "policy", "sandbox_image", "lockfile_sha256", "artifact_sha256",
        "closure_checksum",
    ):  # fmt: skip
        op.drop_column(v, name, schema=PLG)

    op.drop_table("side_effects", schema=ORCH)

    w = "workflow_versions"
    op.drop_constraint(op.f("ck_workflow_versions_schema_version"), w, schema=ORCH, type_="check")
    for name in ("plan_sha256", "plan", "schema_version"):
        op.drop_column(w, name, schema=ORCH)

    s = "task_steps"
    op.execute("UPDATE orch.task_steps SET status = 'failed' WHERE status = 'uncertain'")
    op.execute("UPDATE orch.task_steps SET max_attempts = 5 WHERE max_attempts > 5")
    op.drop_index("ix_orch_task_steps_lease", table_name=s, schema=ORCH)
    op.drop_index("ix_orch_task_steps_ready", table_name=s, schema=ORCH)
    op.drop_index("uq_orch_task_steps_key", table_name=s, schema=ORCH)
    for name in ("iteration", "on_failure", "trigger_rule"):
        op.drop_constraint(op.f(f"ck_task_steps_{name}"), s, schema=ORCH, type_="check")
    _swap_check(s, ORCH, "max_attempts", "max_attempts BETWEEN 1 AND 5", restore=True)
    _swap_check(s, ORCH, "status", f"status IN ({STEP_STATUS_OLD})", restore=True)
    for name in (
        "max_backoff_seconds", "skip_reason", "input_digest", "checkpoint_at", "checkpoint_seq",
        "checkpoint", "next_attempt_at", "ready_at", "heartbeat_at", "fence", "locked_until",
        "lease_owner", "iteration_index", "parent_step_id", "foreach", "on_failure",
        "condition", "trigger_rule", "depends_on", "step_key",
    ):  # fmt: skip
        op.drop_column(s, name, schema=ORCH)

    t = "tasks"
    op.drop_constraint(op.f("ck_tasks_max_parallel"), t, schema=ORCH, type_="check")
    op.drop_constraint(op.f("ck_tasks_engine"), t, schema=ORCH, type_="check")
    for name in (
        "cancel_reason", "plan_sha256", "python_only", "budget_used", "budget", "max_parallel",
        "engine",
    ):  # fmt: skip
        op.drop_column(t, name, schema=ORCH)
