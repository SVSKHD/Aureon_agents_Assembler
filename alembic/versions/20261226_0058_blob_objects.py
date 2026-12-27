"""Large agent artifacts on the HDD: metadata (Phase 5, Workstream E).

- ai.blob_objects: one row per binary object an agent stores under ARTIFACT_STORE_ROOT (the
  HDD). Bytes never enter Postgres; the row holds the owner, the agent namespace, size,
  sha256, retention and state. `reserved_bytes` is taken before the upload starts, under a
  per-agent advisory lock, so concurrent uploads cannot exceed the agent's quota.
  States: writing -> stored | deleted, stored -> deleted (trigger
  blob_objects_guard; identity, owner, agent and the checksum never change once set).

Additive only. The app may SELECT, INSERT and UPDATE, never DELETE or TRUNCATE (a deleted
object stays as a tombstone row; roles.sql section 4d keeps it so). Downgrade drops the table
only while it is empty and refuses otherwise, so it never loses the record of stored files.

Revision ID: 0058
Revises: 0057
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLLBACK_SAFETY = "keep_data"
ROLLBACK_TESTED_BY = "tests/test_artifact_store_db.py"

TABLE = """
CREATE TABLE ai.blob_objects (
  id uuid NOT NULL,
  agent_id varchar(64) NOT NULL,
  owner_user_id uuid,
  name varchar(200) NOT NULL,
  content_type varchar(100) NOT NULL,
  state varchar(10) NOT NULL DEFAULT 'writing',
  reserved_bytes bigint NOT NULL,
  size_bytes bigint,
  sha256 char(64),
  created_at timestamptz NOT NULL DEFAULT now(),
  stored_at timestamptz,
  expires_at timestamptz NOT NULL,
  deleted_at timestamptz,
  delete_reason varchar(40),
  last_verified_at timestamptz,
  verify_ok boolean,
  CONSTRAINT pk_blob_objects PRIMARY KEY (id),
  CONSTRAINT fk_blob_objects_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE SET NULL,
  CONSTRAINT ck_blob_objects_state CHECK (state IN ('writing', 'stored', 'deleted')),
  CONSTRAINT ck_blob_objects_agent_id CHECK (agent_id ~ '^[a-z][a-z0-9_.-]{0,63}$'),
  CONSTRAINT ck_blob_objects_reserved CHECK (reserved_bytes >= 0),
  CONSTRAINT ck_blob_objects_size CHECK (size_bytes IS NULL OR size_bytes BETWEEN 0 AND reserved_bytes),
  CONSTRAINT ck_blob_objects_sha256 CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_blob_objects_stored CHECK (state <> 'stored' OR (sha256 IS NOT NULL AND size_bytes IS NOT NULL AND stored_at IS NOT NULL))
)
"""
INDEXES = (
    "CREATE INDEX ix_blob_objects_agent_state ON ai.blob_objects (agent_id, state)",
    "CREATE INDEX ix_blob_objects_owner ON ai.blob_objects (owner_user_id, created_at)",
    "CREATE INDEX ix_blob_objects_expiry ON ai.blob_objects (expires_at) WHERE state = 'stored'",
)
FUNCTION = """
CREATE FUNCTION ai.blob_objects_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id OR NEW.agent_id IS DISTINCT FROM OLD.agent_id
     OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id AND NEW.owner_user_id IS NOT NULL
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.reserved_bytes IS DISTINCT FROM OLD.reserved_bytes
     OR (OLD.sha256 IS NOT NULL AND NEW.sha256 IS DISTINCT FROM OLD.sha256)
     OR (OLD.size_bytes IS NOT NULL AND NEW.size_bytes IS DISTINCT FROM OLD.size_bytes) THEN
    RAISE EXCEPTION 'blob object % identity and checksum are immutable', OLD.id
      USING ERRCODE = 'restrict_violation';
  END IF;
  IF NOT (NEW.state = OLD.state AND OLD.state <> 'deleted'
          OR OLD.state = 'writing' AND NEW.state IN ('stored', 'deleted')
          OR OLD.state = 'stored' AND NEW.state = 'deleted'
          OR OLD.state = 'deleted' AND NEW.state = 'deleted'
             AND (to_jsonb(NEW) - 'owner_user_id') = (to_jsonb(OLD) - 'owner_user_id')) THEN
    RAISE EXCEPTION 'blob object % cannot go from % to %', OLD.id, OLD.state, NEW.state
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END
$$
"""
TRIGGER = """
CREATE TRIGGER blob_objects_guard BEFORE UPDATE ON ai.blob_objects
  FOR EACH ROW EXECUTE FUNCTION ai.blob_objects_guard()
"""
GRANTS = """
DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'ai', 'USAGE')
  LOOP
    IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
      EXECUTE format('REVOKE DELETE, TRUNCATE ON ai.blob_objects FROM %I', r.rolname);
      EXECUTE format('GRANT SELECT, INSERT, UPDATE ON ai.blob_objects TO %I', r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON ai.blob_objects TO %I', r.rolname);
    END IF;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    for stmt in (TABLE, *INDEXES, FUNCTION, TRIGGER, GRANTS):
        op.execute(stmt)


def downgrade() -> None:
    n = op.get_bind().execute(sa.text("SELECT count(*) FROM ai.blob_objects")).scalar()
    if n:
        raise RuntimeError(
            f"ai.blob_objects records {n} objects stored on the HDD; refusing to drop it"
        )
    op.execute("DROP TABLE ai.blob_objects")
    op.execute("DROP FUNCTION ai.blob_objects_guard()")
