"""Observatory: a per-workflow AI switch (Phase 5, Workstream D).

- orch.workflow_ai_policies: one row per workflow whose AI an owner switched. `ai_enabled =
  false` makes new graph runs of the workflow Python-only (graph_store.create_graph_task), which
  the existing compile-time policy and python_only_scope enforce. It never widens: a
  Python-only workflow version stays Python-only whatever the row says.

Additive only. The app may SELECT, INSERT and UPDATE, never DELETE or TRUNCATE (deleting a row would switch
AI back on silently; roles.sql section 4d keeps it so).
Downgrade drops the table only while it is empty and refuses otherwise (the rows are owner
decisions to switch AI off), so it never loses data.

Revision ID: 0057
Revises: 0056
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# deploy.sh may undo this migration automatically: its downgrade drops only an empty table.
ROLLBACK_SAFETY = "keep_data"
ROLLBACK_TESTED_BY = "tests/test_observatory_insights_db.py"

TABLE = """
CREATE TABLE orch.workflow_ai_policies (
  workflow_id varchar(100) NOT NULL,
  ai_enabled boolean NOT NULL,
  reason varchar(200) NOT NULL DEFAULT '',
  changed_by uuid,
  changed_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_workflow_ai_policies PRIMARY KEY (workflow_id),
  CONSTRAINT fk_workflow_ai_policies_workflow_id_workflows FOREIGN KEY (workflow_id)
    REFERENCES orch.workflows (id) ON DELETE CASCADE,
  CONSTRAINT fk_workflow_ai_policies_changed_by_users FOREIGN KEY (changed_by)
    REFERENCES core.users (id) ON DELETE SET NULL
)
"""

# As migration 0042: the role that can write trading.trading_signals is the app role.
GRANTS = """
DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'orch', 'USAGE')
  LOOP
    IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
      EXECUTE format('REVOKE DELETE, TRUNCATE ON orch.workflow_ai_policies FROM %I',
                     r.rolname);
      EXECUTE format('GRANT SELECT, INSERT, UPDATE ON orch.workflow_ai_policies TO %I',
                     r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON orch.workflow_ai_policies TO %I', r.rolname);
    END IF;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.execute(TABLE)
    op.execute(GRANTS)


def downgrade() -> None:
    n = op.get_bind().execute(sa.text("SELECT count(*) FROM orch.workflow_ai_policies")).scalar()
    if n:
        raise RuntimeError(
            f"orch.workflow_ai_policies holds {n} owner AI switches; refusing to drop it"
        )
    op.execute("DROP TABLE orch.workflow_ai_policies")
