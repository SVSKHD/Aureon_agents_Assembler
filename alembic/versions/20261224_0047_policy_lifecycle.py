"""Phase 3 Workstreams D+E (policy, lifecycle, approvals): idempotent lifecycle requests.

plugins.lifecycle_requests records each finished admin lifecycle mutation of
/api/v1/plugins (validate, request-approval, activate, disable, revoke, import) under the
caller's Idempotency-Key: replaying the same request returns the recorded outcome, reusing a
key for a different request is a 409. Unique (actor_user_id, idempotency_key). Append-only
for the app role (SELECT, INSERT); the read-only role gets SELECT.

Additive: the Phase 2 image never reads or writes it. Downgrade drops it after keeping its
rows in aureon_rollback_kept; a later upgrade restores them (F-2).

Revision ID: 0047
Revises: 0045
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision: str = "0047"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLG = "plugins"

# Same role discovery as 0041/0042/0045: the app role holds INSERT on trading.trading_signals,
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
      EXECUTE format('GRANT SELECT, INSERT ON plugins.lifecycle_requests TO %I', r.rolname);
      EXECUTE format('REVOKE UPDATE, DELETE ON plugins.lifecycle_requests FROM %I', r.rolname);
      EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE plugins.lifecycle_requests_id_seq TO %I',
                     r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON plugins.lifecycle_requests TO %I', r.rolname);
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
        "lifecycle_requests",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("operation", sa.String(32), nullable=False),
        sa.Column("plugin_id", sa.String(100), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("result", pg.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("actor_user_id", "idempotency_key",
                            name="uq_lifecycle_requests_actor_key"),
        sa.CheckConstraint(
            "operation IN ('validate','request_approval','activate','disable','revoke',"
            "'import','lifecycle')",
            name="operation",
        ),
        sa.CheckConstraint("length(request_digest) = 64", name="digest_len"),
        schema=PLG,
    )  # fmt: skip
    op.create_index(
        "ix_lifecycle_requests_plugin", "lifecycle_requests", ["plugin_id", "version"], schema=PLG
    )
    op.execute(GRANTS)
    _restore_table(
        "plugins_lifecycle_requests", "plugins.lifecycle_requests",
        "id, actor_user_id, idempotency_key, operation, plugin_id, version, request_digest, "
        "result, created_at",
    )  # fmt: skip


def downgrade() -> None:
    _keep_table("plugins_lifecycle_requests", "plugins.lifecycle_requests")
    op.drop_index("ix_lifecycle_requests_plugin", "lifecycle_requests", schema=PLG)
    op.drop_table("lifecycle_requests", schema=PLG)
