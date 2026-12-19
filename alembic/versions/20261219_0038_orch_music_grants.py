"""Grant the app roles access to the `orch` and `music` schemas (0036, 0037).

0036 and 0037 created new schemas without grants. On a database with the scoped roles of
deploy/sql/roles.sql the app role (aureon_app) then gets "permission denied for schema music"
until roles.sql is re-applied by a superuser: the music worker crash-looped and the Spasta
music admin page answered HTTP 500 (/api/v1/music/admin/clients). Same pattern as 0025/0027:
every non-superuser role that can use `trading` gets USAGE; roles with DML on
trading.trading_signals get DML (+ sequences), SELECT-only roles get SELECT. Default
privileges cover tables the migrator adds to these schemas later.

Idempotent (a no-op where roles.sql already ran). Grants only: no table or data change.
Downgrade keeps the grants (revoking them would break a running app).

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-19
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = """
DO $$
DECLARE
  r record;
  s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['orch', 'music'] LOOP
    CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
    FOR r IN
      SELECT rolname FROM pg_roles
      WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
        AND has_schema_privilege(oid, 'trading', 'USAGE')
    LOOP
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, r.rolname);
      IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
                       s, r.rolname);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT USAGE, SELECT ON SEQUENCES TO %I', s, r.rolname);
      ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO %I',
                       s, r.rolname);
      END IF;
    END LOOP;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.execute(GRANTS)


def downgrade() -> None:
    # Grants stay: removing them would take the music worker and orch tasks down again.
    pass
