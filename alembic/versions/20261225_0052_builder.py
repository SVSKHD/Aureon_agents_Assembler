"""Phase 4 Dynamic Agent Builder: schema `builder`, budget `builder`, approval policies.

Revision ID: 0052
Revises: 0051 (Learning Studio)

- builder.requirements, workflow_proposals, plugin_proposals, ai_calls, requirement_mappings,
  write_requests (the Idempotency-Key of every builder write)
  (app/models/builder.py). Proposal content is immutable (triggers); revisions are new rows.
- ai.usage budget CHECK gains 'builder'.
- audit.approval_policies: `builder.workflow` requires an approver other than the requester
  (allow_self_approval=false), re-auth, risk high. Inserted only when no policy for that kind
  exists; downgrade removes only the row this revision inserted. `plugin.version` keeps its
  Phase 3 policy.
- Renumbered from 0051 to 0052 when Learning Studio took 0051 on main (never deployed as 0051).

Rollback keeps data (Phase 3 F-2 pattern): a downgrade with builder rows moves the tables into
the private schema `aureon_rollback_kept` (as builder_<table>), and the next upgrade moves them
back unchanged. Nothing is dropped while it holds rows.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa

from alembic import op

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels = None
depends_on = None

LOG = logging.getLogger("alembic.runtime.migration")
S = "builder"
KEEP = "aureon_rollback_kept"
CK = "ck_usage_budget"
OLD_BUDGETS = (
    "budget IN ('investments','business','chat','reserve','kratos','fitness','places','learning')"
)
NEW_BUDGETS = (
    "budget IN ('investments','business','chat','reserve','kratos','fitness','places','learning',"
    "'builder')"
)
# Parents first (create order); reversed for drop.
TABLES = ("requirements", "workflow_proposals", "plugin_proposals", "ai_calls",
          "requirement_mappings", "write_requests")  # fmt: skip
POLICY_MARK = "phase4:0052"
# Only the new kind. `plugin.version` keeps the policy it resolves to today (Phase 3 behaviour is
# unchanged); a stricter policy for generated plugins is an owner decision before activation.
POLICIES = (
    ("builder.workflow", "Publish a builder workflow proposal as an immutable workflow version"),
)

DDL = """
CREATE TABLE builder.requirements (
  id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  idempotency_key varchar(128) NOT NULL,
  request_digest varchar(64) NOT NULL,
  text text NOT NULL,
  params jsonb NOT NULL DEFAULT '{}'::jsonb,
  ai_mode varchar(8) NOT NULL,
  requirement_key varchar(64) NOT NULL,
  outcome varchar(32) NOT NULL,
  resolution jsonb NOT NULL,
  correlation_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_requirements PRIMARY KEY (id),
  CONSTRAINT fk_requirements_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE CASCADE,
  CONSTRAINT uq_requirements_owner_idem UNIQUE (owner_user_id, idempotency_key),
  CONSTRAINT ck_requirements_ai_mode CHECK (ai_mode IN ('off', 'allowed')),
  CONSTRAINT ck_requirements_outcome CHECK (outcome IN ('reuse_workflow', 'needs_parameters',
    'compose', 'ambiguous', 'needs_ai_design', 'capability_gap')),
  CONSTRAINT ck_requirements_text_length CHECK (char_length(text) BETWEEN 1 AND 20000),
  CONSTRAINT ck_requirements_requirement_key_length CHECK (char_length(requirement_key) = 64),
  CONSTRAINT ck_requirements_request_digest_length CHECK (char_length(request_digest) = 64)
);
CREATE INDEX ix_builder_requirements_owner_created
  ON builder.requirements (owner_user_id, created_at);
CREATE INDEX ix_builder_requirements_key ON builder.requirements (requirement_key);

CREATE TABLE builder.workflow_proposals (
  id uuid NOT NULL,
  requirement_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  revision integer NOT NULL,
  parent_id uuid,
  origin varchar(16) NOT NULL,
  definition jsonb NOT NULL,
  definition_sha256 varchar(64) NOT NULL,
  compile jsonb NOT NULL,
  context_sha256 varchar(64),
  reused_workflow_id varchar(100),
  reused_version integer,
  status varchar(16) NOT NULL,
  approval_request_id uuid,
  published_workflow_id varchar(100),
  published_version integer,
  note varchar(500),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_workflow_proposals PRIMARY KEY (id),
  CONSTRAINT fk_workflow_proposals_requirement_id_requirements FOREIGN KEY (requirement_id)
    REFERENCES builder.requirements (id) ON DELETE CASCADE,
  CONSTRAINT fk_workflow_proposals_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE CASCADE,
  CONSTRAINT fk_workflow_proposals_parent_id_workflow_proposals FOREIGN KEY (parent_id)
    REFERENCES builder.workflow_proposals (id) ON DELETE SET NULL,
  CONSTRAINT uq_workflow_proposals_revision UNIQUE (requirement_id, revision),
  CONSTRAINT ck_workflow_proposals_origin CHECK (origin IN ('reuse', 'compose', 'ai', 'edit')),
  CONSTRAINT ck_workflow_proposals_status CHECK (status IN ('invalid', 'valid', 'blocked',
    'submitted', 'published', 'rejected', 'invalidated', 'superseded')),
  CONSTRAINT ck_workflow_proposals_revision CHECK (revision >= 1),
  CONSTRAINT ck_workflow_proposals_definition_sha256_length
    CHECK (char_length(definition_sha256) = 64)
);
CREATE INDEX ix_builder_workflow_proposals_owner
  ON builder.workflow_proposals (owner_user_id, created_at);
CREATE INDEX ix_builder_workflow_proposals_context
  ON builder.workflow_proposals (owner_user_id, context_sha256);

CREATE TABLE builder.plugin_proposals (
  id uuid NOT NULL,
  requirement_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  gap_key varchar(40) NOT NULL,
  revision integer NOT NULL,
  parent_id uuid,
  spec jsonb NOT NULL,
  spec_sha256 varchar(64) NOT NULL,
  files jsonb,
  manifest jsonb,
  bundle bytea,
  bundle_sha256 varchar(64),
  provenance jsonb,
  static_report jsonb,
  stage varchar(32) NOT NULL,
  error_code varchar(64),
  registry_plugin_id varchar(100),
  registry_version varchar(32),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_plugin_proposals PRIMARY KEY (id),
  CONSTRAINT fk_plugin_proposals_requirement_id_requirements FOREIGN KEY (requirement_id)
    REFERENCES builder.requirements (id) ON DELETE CASCADE,
  CONSTRAINT fk_plugin_proposals_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE CASCADE,
  CONSTRAINT fk_plugin_proposals_parent_id_plugin_proposals FOREIGN KEY (parent_id)
    REFERENCES builder.plugin_proposals (id) ON DELETE SET NULL,
  CONSTRAINT uq_plugin_proposals_revision UNIQUE (requirement_id, gap_key, revision),
  CONSTRAINT ck_plugin_proposals_stage CHECK (stage IN ('spec_ready', 'generation_failed',
    'generated', 'static_failed', 'static_passed', 'draft_registered',
    'sandbox_validation_pending', 'sandbox_validation_passed', 'approval_pending', 'approved',
    'active', 'rejected', 'superseded', 'disabled', 'deprecated', 'revoked')),
  CONSTRAINT ck_plugin_proposals_revision CHECK (revision >= 1),
  CONSTRAINT ck_plugin_proposals_spec_sha256_length CHECK (char_length(spec_sha256) = 64),
  CONSTRAINT ck_plugin_proposals_bundle_sha256_length
    CHECK (bundle_sha256 IS NULL OR char_length(bundle_sha256) = 64),
  CONSTRAINT ck_plugin_proposals_bundle_and_sha256_together
    CHECK ((bundle IS NULL) = (bundle_sha256 IS NULL)),
  CONSTRAINT ck_plugin_proposals_bundle_size
    CHECK (bundle IS NULL OR octet_length(bundle) BETWEEN 1 AND 2097152)
);
CREATE INDEX ix_builder_plugin_proposals_owner
  ON builder.plugin_proposals (owner_user_id, created_at);
CREATE INDEX ix_builder_plugin_proposals_spec
  ON builder.plugin_proposals (owner_user_id, spec_sha256);

CREATE TABLE builder.ai_calls (
  id bigint GENERATED ALWAYS AS IDENTITY,
  at timestamptz NOT NULL DEFAULT now(),
  owner_user_id uuid NOT NULL,
  requirement_id uuid,
  workflow_proposal_id uuid,
  plugin_proposal_id uuid,
  purpose varchar(40) NOT NULL,
  reason varchar(500) NOT NULL,
  provider varchar(20),
  model_requested varchar(100),
  model_actual varchar(100),
  usage_id bigint,
  attempt smallint NOT NULL DEFAULT 0,
  retry_count smallint,
  result varchar(16) NOT NULL,
  error_code varchar(64),
  duration_ms integer,
  input_tokens integer,
  output_tokens integer,
  cost_usd numeric(12, 6),
  cost_known boolean NOT NULL DEFAULT false,
  correlation_id uuid,
  CONSTRAINT pk_ai_calls PRIMARY KEY (id),
  CONSTRAINT fk_ai_calls_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE CASCADE,
  CONSTRAINT fk_ai_calls_requirement_id_requirements FOREIGN KEY (requirement_id)
    REFERENCES builder.requirements (id) ON DELETE CASCADE,
  CONSTRAINT fk_ai_calls_workflow_proposal_id_workflow_proposals
    FOREIGN KEY (workflow_proposal_id)
    REFERENCES builder.workflow_proposals (id) ON DELETE SET NULL,
  CONSTRAINT fk_ai_calls_plugin_proposal_id_plugin_proposals FOREIGN KEY (plugin_proposal_id)
    REFERENCES builder.plugin_proposals (id) ON DELETE SET NULL,
  CONSTRAINT fk_ai_calls_usage_id_usage FOREIGN KEY (usage_id)
    REFERENCES ai.usage (id) ON DELETE SET NULL,
  CONSTRAINT ck_ai_calls_purpose CHECK (purpose IN ('requirement_interpretation',
    'workflow_generation', 'capability_generation')),
  CONSTRAINT ck_ai_calls_result CHECK (result IN ('ok', 'invalid_output', 'refused',
    'blocked', 'error')),
  CONSTRAINT ck_ai_calls_attempt CHECK (attempt >= 0)
);
CREATE INDEX ix_builder_ai_calls_requirement ON builder.ai_calls (requirement_id);
CREATE INDEX ix_builder_ai_calls_owner_at ON builder.ai_calls (owner_user_id, at);

CREATE TABLE builder.requirement_mappings (
  id bigint GENERATED ALWAYS AS IDENTITY,
  requirement_key varchar(64) NOT NULL,
  workflow_id varchar(100) NOT NULL,
  workflow_version integer NOT NULL,
  source_proposal_id uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_requirement_mappings PRIMARY KEY (id),
  CONSTRAINT fk_requirement_mappings_workflow_id_workflows FOREIGN KEY (workflow_id)
    REFERENCES orch.workflows (id) ON DELETE RESTRICT,
  CONSTRAINT fk_requirement_mappings_source_proposal_id_workflow_proposals
    FOREIGN KEY (source_proposal_id)
    REFERENCES builder.workflow_proposals (id) ON DELETE SET NULL,
  CONSTRAINT uq_requirement_mappings
    UNIQUE (requirement_key, workflow_id, workflow_version)
);
CREATE INDEX ix_builder_requirement_mappings_key
  ON builder.requirement_mappings (requirement_key);

CREATE TABLE builder.write_requests (
  id bigint GENERATED ALWAYS AS IDENTITY,
  owner_user_id uuid NOT NULL,
  idempotency_key varchar(128) NOT NULL,
  action varchar(40) NOT NULL,
  request_digest varchar(64) NOT NULL,
  result_kind varchar(32) NOT NULL,
  result_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_write_requests PRIMARY KEY (id),
  CONSTRAINT fk_write_requests_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE CASCADE,
  CONSTRAINT uq_write_requests_owner_key UNIQUE (owner_user_id, idempotency_key),
  CONSTRAINT ck_write_requests_request_digest_length CHECK (char_length(request_digest) = 64)
);

-- Proposal content is immutable; revisions are new rows. Status columns stay writable.
CREATE OR REPLACE FUNCTION builder.forbid_proposal_content_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_TABLE_NAME = 'ai_calls' THEN
    -- Append-only, except that a call is linked once to the proposal it produced.
    IF OLD.workflow_proposal_id IS NOT NULL
       OR (to_jsonb(NEW) - 'workflow_proposal_id') IS DISTINCT FROM
          (to_jsonb(OLD) - 'workflow_proposal_id') THEN
      RAISE EXCEPTION 'AI call record % is immutable', OLD.id
        USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_TABLE_NAME = 'workflow_proposals' THEN
    IF NEW.requirement_id IS DISTINCT FROM OLD.requirement_id
       OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id
       OR NEW.revision IS DISTINCT FROM OLD.revision
       OR NEW.origin IS DISTINCT FROM OLD.origin
       OR NEW.definition IS DISTINCT FROM OLD.definition
       OR NEW.definition_sha256 IS DISTINCT FROM OLD.definition_sha256
       OR NEW.compile IS DISTINCT FROM OLD.compile
       OR NEW.context_sha256 IS DISTINCT FROM OLD.context_sha256
       OR NEW.reused_workflow_id IS DISTINCT FROM OLD.reused_workflow_id
       OR NEW.reused_version IS DISTINCT FROM OLD.reused_version
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
      RAISE EXCEPTION 'workflow proposal % content is immutable', OLD.id
        USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.published_workflow_id IS NOT NULL
       AND (NEW.published_workflow_id IS DISTINCT FROM OLD.published_workflow_id
            OR NEW.published_version IS DISTINCT FROM OLD.published_version) THEN
      RAISE EXCEPTION 'workflow proposal % is already published', OLD.id
        USING ERRCODE = 'restrict_violation';
    END IF;
  ELSE
    IF NEW.requirement_id IS DISTINCT FROM OLD.requirement_id
       OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id
       OR NEW.gap_key IS DISTINCT FROM OLD.gap_key
       OR NEW.revision IS DISTINCT FROM OLD.revision
       OR NEW.spec IS DISTINCT FROM OLD.spec
       OR NEW.spec_sha256 IS DISTINCT FROM OLD.spec_sha256
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR (OLD.files IS NOT NULL AND NEW.files IS DISTINCT FROM OLD.files)
       OR (OLD.manifest IS NOT NULL AND NEW.manifest IS DISTINCT FROM OLD.manifest)
       OR (OLD.bundle IS NOT NULL AND NEW.bundle IS DISTINCT FROM OLD.bundle)
       OR (OLD.bundle_sha256 IS NOT NULL AND NEW.bundle_sha256 IS DISTINCT FROM OLD.bundle_sha256)
       OR (OLD.provenance IS NOT NULL AND NEW.provenance IS DISTINCT FROM OLD.provenance)
       OR (OLD.static_report IS NOT NULL
           AND NEW.static_report IS DISTINCT FROM OLD.static_report)
       OR (OLD.registry_plugin_id IS NOT NULL
           AND (NEW.registry_plugin_id IS DISTINCT FROM OLD.registry_plugin_id
                OR NEW.registry_version IS DISTINCT FROM OLD.registry_version)) THEN
      RAISE EXCEPTION 'plugin proposal % content is immutable', OLD.id
        USING ERRCODE = 'restrict_violation';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER workflow_proposals_immutable BEFORE UPDATE ON builder.workflow_proposals
  FOR EACH ROW EXECUTE FUNCTION builder.forbid_proposal_content_change();
CREATE TRIGGER plugin_proposals_immutable BEFORE UPDATE ON builder.plugin_proposals
  FOR EACH ROW EXECUTE FUNCTION builder.forbid_proposal_content_change();
CREATE TRIGGER ai_calls_link_once BEFORE UPDATE ON builder.ai_calls
  FOR EACH ROW EXECUTE FUNCTION builder.forbid_proposal_content_change();
"""

# Grants follow roles.sql (as migrations 0042/0050 do): roles that can write
# trading.trading_signals are the app role; SELECT-only roles are read-only. Requirements,
# AI call records and mappings are append-only for the app (no UPDATE, no DELETE).
GRANTS = """
DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'trading', 'USAGE')
  LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA builder TO %I', r.rolname);
    IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
      EXECUTE format('GRANT SELECT, INSERT ON builder.requirements, builder.ai_calls, '
                     'builder.requirement_mappings, builder.write_requests TO %I', r.rolname);
      -- One column only, NULL -> proposal id once (trigger ai_calls_link_once).
      EXECUTE format('GRANT UPDATE (workflow_proposal_id) ON builder.ai_calls TO %I',
                     r.rolname);
      EXECUTE format('GRANT SELECT, INSERT, UPDATE ON builder.workflow_proposals, '
                     'builder.plugin_proposals TO %I', r.rolname);
      EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA builder TO %I',
                     r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA builder TO %I', r.rolname);
    END IF;
  END LOOP;
END
$$;
"""


def _statements(sql: str) -> list[str]:
    """Split on `;` outside dollar-quoted bodies (asyncpg runs one statement per call)."""
    out, buf, in_body = [], [], False
    for line in sql.splitlines(keepends=True):
        if line.lstrip().startswith("--") and not in_body:
            continue
        buf.append(line)
        in_body ^= line.count("$$") % 2 == 1
        if not in_body and line.rstrip().endswith(";"):
            stmt = "".join(buf).strip().rstrip(";").strip()
            if stmt:
                out.append(stmt)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _scalar(sql: str) -> object:
    return op.get_bind().scalar(sa.text(sql))


# A kept table must not pin anything a further downgrade drops (orch.workflows, core.users,
# ai.usage): the foreign keys that leave `builder` are recorded and dropped on keep, and
# re-added on restore. Keys between builder tables travel with the tables.
FK_KEEP = "builder_external_fks"
_EXTERNAL_FKS = """
SELECT t.relname AS tbl, c.conname AS name, pg_get_constraintdef(c.oid) AS def
FROM pg_constraint c
JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace
JOIN pg_class r ON r.oid = c.confrelid JOIN pg_namespace rn ON rn.oid = r.relnamespace
WHERE c.contype = 'f' AND n.nspname = 'builder' AND rn.nspname <> 'builder'
ORDER BY 1, 2
"""


def _keep_external_fks() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text(_EXTERNAL_FKS)).all()
    op.execute(f"CREATE TABLE {KEEP}.{FK_KEEP} (tbl text NOT NULL, name text NOT NULL, "
               "def text NOT NULL)")  # fmt: skip
    for tbl, name, definition in rows:
        bind.execute(
            sa.text(f"INSERT INTO {KEEP}.{FK_KEEP} VALUES (:t, :n, :d)"),  # noqa: S608 (fixed names)
            {"t": tbl, "n": name, "d": definition},
        )
        op.execute(f'ALTER TABLE builder."{tbl}" DROP CONSTRAINT "{name}"')


def _restore_external_fks() -> None:
    """Re-add the recorded keys. A key whose referenced rows are gone (e.g. after a downgrade
    to base) is added NOT VALID: it holds for new rows, and the gap is logged."""
    bind = op.get_bind()
    if not _scalar(f"SELECT to_regclass('{KEEP}.{FK_KEEP}') IS NOT NULL"):
        return
    rows = bind.execute(sa.text(f"SELECT tbl, name, def FROM {KEEP}.{FK_KEEP}")).all()  # noqa: S608 (fixed names)
    for tbl, name, definition in rows:
        op.execute(f'ALTER TABLE builder."{tbl}" ADD CONSTRAINT "{name}" {definition} NOT VALID')
        try:
            with bind.begin_nested():
                bind.execute(sa.text(f'ALTER TABLE builder."{tbl}" VALIDATE CONSTRAINT "{name}"'))
        except sa.exc.DBAPIError:
            LOG.warning("rollback keep: %s.%s restored NOT VALID (referenced rows are gone)",
                        tbl, name)  # fmt: skip
    op.execute(f"DROP TABLE {KEEP}.{FK_KEEP}")


def _kept(table: str) -> bool:
    return bool(_scalar(f"SELECT to_regclass('{KEEP}.builder_{table}') IS NOT NULL"))


def upgrade() -> None:
    op.execute(f"ALTER TABLE ai.usage DROP CONSTRAINT {CK}")
    op.execute(f"ALTER TABLE ai.usage ADD CONSTRAINT {CK} CHECK ({NEW_BUDGETS})")
    op.execute("CREATE SCHEMA IF NOT EXISTS builder")
    if all(_kept(t) for t in TABLES):
        # A downgrade kept builder data: move it back unchanged. Triggers, indexes, internal
        # FKs and grants travel with the tables; the trigger function was kept with them; the
        # FKs leaving `builder` were recorded on keep and are re-added here.
        op.execute(f"ALTER FUNCTION {KEEP}.forbid_proposal_content_change() SET SCHEMA builder")
        for t in TABLES:
            op.execute(f"ALTER TABLE {KEEP}.builder_{t} SET SCHEMA builder")
            op.execute(f"ALTER TABLE builder.builder_{t} RENAME TO {t}")
        _restore_external_fks()
        left = _scalar(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'aureon_rollback_kept'"
        )
        if not left:
            op.execute(f"DROP SCHEMA IF EXISTS {KEEP}")
        LOG.info("rollback keep: builder tables restored from %s", KEEP)
    elif any(_kept(t) for t in TABLES):
        raise RuntimeError(
            f"refusing to upgrade: only some builder tables are in {KEEP}; restore or move "
            "them by hand (docs/platform/PHASE_4_DEPLOYMENT_RUNBOOK.md)"
        )
    else:
        for stmt in _statements(DDL):
            op.execute(stmt)
    op.execute(GRANTS)
    for kind, description in POLICIES:
        op.execute(
            sa.text(
                "INSERT INTO audit.approval_policies (kind_pattern, required_approvals, "
                "allow_self_approval, require_reauth, reauth_max_age_seconds, risk_level, "
                "description, enabled) VALUES (:k, 1, false, true, 300, 'high', :d, true) "
                "ON CONFLICT (kind_pattern) DO NOTHING"
            ).bindparams(k=kind, d=f"{description} [{POLICY_MARK}]")
        )


def downgrade() -> None:
    for kind, description in POLICIES:
        op.execute(
            sa.text(
                "DELETE FROM audit.approval_policies WHERE kind_pattern = :k AND description = :d"
            ).bindparams(k=kind, d=f"{description} [{POLICY_MARK}]")
        )
    counts = {
        t: _scalar(f"SELECT count(*) FROM builder.{t}")  # noqa: S608 (fixed names)
        for t in TABLES
    }
    if any(counts.values()):
        if any(_kept(t) for t in TABLES):
            raise RuntimeError(
                f"refusing to downgrade: {KEEP} already holds builder tables from an earlier "
                "downgrade; review them first"
            )
        op.execute(f"CREATE SCHEMA IF NOT EXISTS {KEEP}")
        op.execute(f"REVOKE ALL ON SCHEMA {KEEP} FROM PUBLIC")
        _keep_external_fks()
        for t in TABLES:
            op.execute(f"ALTER TABLE builder.{t} RENAME TO builder_{t}")
            op.execute(f"ALTER TABLE builder.builder_{t} SET SCHEMA {KEEP}")
        op.execute(f"ALTER FUNCTION builder.forbid_proposal_content_change() SET SCHEMA {KEEP}")
        LOG.warning(
            "rollback keep: builder data kept in %s (%s); the next upgrade restores it",
            KEEP,
            ", ".join(f"{n} {t}" for t, n in counts.items() if n),
        )
    else:
        for t in reversed(TABLES):
            op.execute(f"DROP TABLE builder.{t}")
        op.execute("DROP FUNCTION IF EXISTS builder.forbid_proposal_content_change()")
    op.execute("DROP SCHEMA IF EXISTS builder")
    builder_usage = _scalar("SELECT count(*) FROM ai.usage WHERE budget = 'builder'")
    op.execute(f"ALTER TABLE ai.usage DROP CONSTRAINT {CK}")
    op.execute(f"ALTER TABLE ai.usage ADD CONSTRAINT {CK} CHECK ({OLD_BUDGETS}) NOT VALID")
    if not builder_usage:
        op.execute(f"ALTER TABLE ai.usage VALIDATE CONSTRAINT {CK}")
