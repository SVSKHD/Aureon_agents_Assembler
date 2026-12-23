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

Rollback keeps Phase 3 data (F-2). Before it drops anything, downgrade copies the rows and
columns it is about to lose into the private schema `aureon_rollback_kept` (owner only, no
grants, no constraints): graph workflow definitions' schema_version / plan / plan_sha256, graph
run and step metadata, plugin version definition columns, execution resource records, the
side-effect ledger and the artifact store. It refuses while a graph run is unfinished. A later
upgrade restores what is unchanged since the downgrade (identity columns match; runs and
executions still have the status and timestamp they had) and drops the kept tables it
emptied. Rows that changed meanwhile stay in the kept schema for an operator, with a warning.

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-24
"""

import logging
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

STEP_STATUS_OLD = (
    "'pending','awaiting_approval','running','succeeded','failed','skipped','cancelled'"
)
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


# --- Rollback keep (F-2) --------------------------------------------------------------------
# Self-contained on purpose (migrations never import app code); 0047 and 0049 carry the same
# small row helpers.
KEEP = "aureon_rollback_kept"
LOG = logging.getLogger("alembic.runtime.migration")

TASK_KEEP_WHERE = (
    "t.engine <> 'sequential' OR t.max_parallel IS NOT NULL OR t.budget <> '{}'::jsonb "
    "OR t.budget_used <> '{}'::jsonb OR t.python_only OR t.plan_sha256 IS NOT NULL "
    "OR t.cancel_reason IS NOT NULL"
)
TASK_COLS = (
    "engine", "max_parallel", "budget", "budget_used", "python_only", "plan_sha256",
    "cancel_reason",
)  # fmt: skip
STEP_COLS = (
    "step_key", "depends_on", "trigger_rule", "condition", "on_failure", "foreach",
    "parent_step_id", "iteration_index", "lease_owner", "locked_until", "fence",
    "heartbeat_at", "ready_at", "next_attempt_at", "checkpoint", "checkpoint_seq",
    "checkpoint_at", "input_digest", "skip_reason", "max_backoff_seconds",
)  # fmt: skip
VERSION_COLS = (
    "closure_checksum", "artifact_sha256", "lockfile_sha256", "sandbox_image", "policy",
    "approval_request_id",
)  # fmt: skip
EXEC_COLS = (
    "isolation", "worker_id", "sandbox_id", "fence", "queued_at", "queue_ms", "cpu_ms",
    "peak_memory_bytes", "resource_source", "policy_digest", "policy_violations",
    "artifact_sha256",
)  # fmt: skip


def _kept(name: str) -> bool:
    return bool(
        op.get_bind().scalar(sa.text("SELECT to_regclass(:n) IS NOT NULL"), {"n": f"{KEEP}.{name}"})
    )


def _keep(name: str, select_sql: str) -> int:
    """Copy rows a downgrade is about to drop into KEEP.<name>. Nothing is created for none."""
    n = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM ({select_sql}) q"))
    if not n:
        return 0
    if _kept(name):
        raise RuntimeError(
            f"{KEEP}.{name} still holds rows from an earlier downgrade that were not restored; "
            "review and archive them before downgrading again"
        )
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {KEEP}")
    op.execute(f"REVOKE ALL ON SCHEMA {KEEP} FROM PUBLIC")
    op.execute(f"CREATE TABLE {KEEP}.{name} AS {select_sql}")
    LOG.info("rollback keep: %s rows kept in %s.%s", n, KEEP, name)
    return int(n)


def _columns(schema: str, table: str) -> list[str]:
    rows = op.get_bind().execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = :s AND table_name = :t ORDER BY ordinal_position"
        ),
        {"s": schema, "t": table},
    )
    return [r[0] for r in rows]


def _finish_kept(name: str, target: str | None = None) -> None:
    """Forget kept rows whose target row was deleted meanwhile (nothing to restore onto), drop
    an emptied kept table (and the schema once it is empty); warn about changed leftovers."""
    if target is not None:
        op.execute(
            f"DELETE FROM {KEEP}.{name} k WHERE NOT EXISTS "
            f"(SELECT 1 FROM {target} x WHERE x.id = k.id)"
        )
    left = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {KEEP}.{name}"))
    if left:
        LOG.warning(
            "rollback keep: %s rows in %s.%s changed after the downgrade and were not "
            "restored; they stay there for review",
            left, KEEP, name,
        )  # fmt: skip
        return
    op.execute(f"DROP TABLE {KEEP}.{name}")
    empty = not op.get_bind().scalar(
        sa.text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :k"),
        {"k": KEEP},
    )  # fmt: skip
    if empty:
        op.execute(f"DROP SCHEMA IF EXISTS {KEEP}")


def _restore_rows(name: str, schema: str, table: str) -> None:
    """Re-insert kept rows of a table the downgrade dropped (identity values kept)."""
    if not _kept(name):
        return
    have = set(_columns(KEEP, name))
    cols = ", ".join(c for c in _columns(schema, table) if c in have)
    op.execute(
        f"INSERT INTO {schema}.{table} ({cols}) OVERRIDING SYSTEM VALUE "
        f"SELECT {cols} FROM {KEEP}.{name} ON CONFLICT DO NOTHING"
    )
    if "id" in have and op.get_bind().scalar(
        sa.text("SELECT pg_get_serial_sequence(:t, 'id') IS NOT NULL"), {"t": f"{schema}.{table}"}
    ):
        op.execute(
            f"SELECT setval(pg_get_serial_sequence('{schema}.{table}', 'id'), "
            f"GREATEST((SELECT max(id) FROM {schema}.{table}), 1))"
        )
    op.execute(
        f"DELETE FROM {KEEP}.{name} k WHERE EXISTS "
        f"(SELECT 1 FROM {schema}.{table} r WHERE r.{_pk(schema, table)} = k.{_pk(schema, table)})"
    )
    _finish_kept(name)


def _pk(schema: str, table: str) -> str:
    return "sha256" if (schema, table) == (PLG, "artifacts") else "id"


def _set(cols: tuple[str, ...], alias: str = "k") -> str:
    return ", ".join(f"{c} = {alias}.{c}" for c in cols)


def _keep_all() -> None:
    """Downgrade, before anything is changed or dropped."""
    live = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM orch.tasks WHERE engine = 'graph' "
                "AND status NOT IN ('succeeded','failed','cancelled')")
    )  # fmt: skip
    if live:
        raise RuntimeError(
            f"{live} graph run(s) are unfinished: let them finish or cancel them before "
            "downgrading below 0045 (the Phase 2 engine cannot run them)"
        )
    _keep(
        "orch_workflow_versions",
        "SELECT id, workflow_id, version, sha256, schema_version, plan, plan_sha256 "
        "FROM orch.workflow_versions "
        "WHERE schema_version <> 1 OR plan IS NOT NULL OR plan_sha256 IS NOT NULL",
    )
    _keep(
        "orch_tasks",
        f"SELECT t.id, t.status, t.updated_at, {', '.join('t.' + c for c in TASK_COLS)} "
        f"FROM orch.tasks t WHERE {TASK_KEEP_WHERE}",
    )
    _keep(
        "orch_task_steps",
        f"SELECT s.id, s.task_id, s.status, s.max_attempts, "
        f"{', '.join('s.' + c for c in STEP_COLS)} "
        f"FROM orch.task_steps s JOIN orch.tasks t ON t.id = s.task_id WHERE {TASK_KEEP_WHERE}",
    )
    _keep(
        "plugins_plugin_versions",
        f"SELECT id, checksum, lifecycle, side_effect, {', '.join(VERSION_COLS)} "
        "FROM plugins.plugin_versions WHERE closure_checksum IS NOT NULL "
        "OR artifact_sha256 IS NOT NULL OR lockfile_sha256 IS NOT NULL "
        "OR sandbox_image IS NOT NULL OR policy <> '{}'::jsonb "
        "OR approval_request_id IS NOT NULL OR lifecycle = 'pending_approval' "
        "OR side_effect = 'stop'",
    )
    _keep(
        "plugins_executions",
        f"SELECT id, status, finished_at, {', '.join(EXEC_COLS)} FROM plugins.executions "
        "WHERE status = 'cancelled' OR policy_violations <> '[]'::jsonb OR "
        + " OR ".join(f"{c} IS NOT NULL" for c in EXEC_COLS if c != "policy_violations"),
    )
    _keep("orch_side_effects", "SELECT * FROM orch.side_effects")
    _keep("plugins_artifacts", "SELECT * FROM plugins.artifacts")


def _restore_all() -> None:
    """Upgrade, after every column, CHECK and trigger exists again."""
    _restore_rows("plugins_artifacts", PLG, "artifacts")
    if _kept("orch_side_effects"):
        # orch.side_effects.task_id is ON DELETE SET NULL: runs deleted meanwhile lose the link.
        op.execute(
            f"UPDATE {KEEP}.orch_side_effects k SET task_id = NULL WHERE task_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM orch.tasks t WHERE t.id = k.task_id)"
        )
        _restore_rows("orch_side_effects", ORCH, "side_effects")

    if _kept("orch_workflow_versions"):
        match = (
            "w.id = k.id AND w.workflow_id = k.workflow_id AND w.version = k.version "
            "AND w.sha256 = k.sha256"
        )
        op.execute("ALTER TABLE orch.workflow_versions DISABLE TRIGGER workflow_versions_immutable")
        op.execute(
            "UPDATE orch.workflow_versions w SET schema_version = k.schema_version, "
            f"plan = k.plan, plan_sha256 = k.plan_sha256 FROM {KEEP}.orch_workflow_versions k "
            f"WHERE {match}"
        )
        op.execute("ALTER TABLE orch.workflow_versions ENABLE TRIGGER workflow_versions_immutable")
        op.execute(
            f"DELETE FROM {KEEP}.orch_workflow_versions k USING orch.workflow_versions w "
            f"WHERE {match}"
        )
        _finish_kept("orch_workflow_versions", "orch.workflow_versions")

    if _kept("orch_tasks"):
        same = "t.id = kt.id AND t.status = kt.status AND t.updated_at = kt.updated_at"
        if _kept("orch_task_steps"):
            op.execute(
                f"UPDATE orch.task_steps s SET status = k.status, max_attempts = k.max_attempts, "
                f"{_set(STEP_COLS)} FROM {KEEP}.orch_task_steps k "
                f"WHERE s.id = k.id AND s.task_id = k.task_id AND EXISTS (SELECT 1 FROM "
                f"{KEEP}.orch_tasks kt JOIN orch.tasks t ON {same} WHERE kt.id = k.task_id)"
            )
            op.execute(
                f"DELETE FROM {KEEP}.orch_task_steps k WHERE EXISTS (SELECT 1 FROM "
                f"{KEEP}.orch_tasks kt JOIN orch.tasks t ON {same} WHERE kt.id = k.task_id)"
            )
            _finish_kept("orch_task_steps", "orch.task_steps")
        op.execute(
            f"UPDATE orch.tasks t SET {_set(TASK_COLS, 'kt')} FROM {KEEP}.orch_tasks kt "
            f"WHERE {same}"
        )
        op.execute(f"DELETE FROM {KEEP}.orch_tasks kt USING orch.tasks t WHERE {same}")
        _finish_kept("orch_tasks", "orch.tasks")

    if _kept("plugins_plugin_versions"):
        match = "v.id = k.id AND v.checksum = k.checksum"
        op.execute("ALTER TABLE plugins.plugin_versions DISABLE TRIGGER plugin_versions_immutable")
        op.execute(
            f"UPDATE plugins.plugin_versions v SET {_set(VERSION_COLS)}, "
            "lifecycle = CASE WHEN k.lifecycle = 'pending_approval' AND v.lifecycle = 'validated' "
            "THEN 'pending_approval' ELSE v.lifecycle END, "
            "side_effect = CASE WHEN k.side_effect = 'stop' AND v.side_effect = 'external_write' "
            f"THEN 'stop' ELSE v.side_effect END FROM {KEEP}.plugins_plugin_versions k "
            f"WHERE {match}"
        )
        op.execute("ALTER TABLE plugins.plugin_versions ENABLE TRIGGER plugin_versions_immutable")
        op.execute(
            f"DELETE FROM {KEEP}.plugins_plugin_versions k USING plugins.plugin_versions v "
            f"WHERE {match}"
        )
        _finish_kept("plugins_plugin_versions", "plugins.plugin_versions")

    if _kept("plugins_executions"):
        match = (
            "e.id = k.id AND e.finished_at IS NOT DISTINCT FROM k.finished_at AND "
            "(e.status = k.status OR (k.status = 'cancelled' AND e.status = 'failed'))"
        )
        op.execute(
            f"UPDATE plugins.executions e SET status = k.status, {_set(EXEC_COLS)} "
            f"FROM {KEEP}.plugins_executions k WHERE {match}"
        )
        op.execute(
            f"DELETE FROM {KEEP}.plugins_executions k USING plugins.executions e WHERE {match}"
        )
        _finish_kept("plugins_executions", "plugins.executions")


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
    _restore_all()


def downgrade() -> None:
    _keep_all()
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
