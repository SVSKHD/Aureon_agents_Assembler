"""Builder AI: an atomic daily call limit (Phase 5, Workstream C).

- builder.ai_reservations: one row per builder model call a user is allowed to send, taken
  BEFORE the call under a per-user advisory lock and committed in its own transaction, so two
  requests at once can never both slip under BUILDER_AI_CALLS_PER_DAY (the old check counted
  builder.ai_calls rows, which are written after the call and roll back with the caller).
  `state`: reserved (taken, outcome not yet known; a crash leaves it here and it keeps
  counting) -> sent (the request reached the gateway's provider path) or released (the
  gateway refused it before anything was sent). Only `reserved` rows change, once
  (trigger ai_reservations_settle_once).

Additive only. The app may SELECT and INSERT, and UPDATE only state, usage_id, call_id and
settled_at. Downgrade drops the table only while it is empty and refuses otherwise (the
reservations are the day's spend record), so it never loses data.

Revision ID: 0056
Revises: 0055
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0056"
down_revision: str | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# deploy.sh may undo this migration automatically: its downgrade drops only an empty table.
ROLLBACK_SAFETY = "keep_data"
ROLLBACK_TESTED_BY = "tests/test_builder_ai_reservations_db.py"

TABLE = """
CREATE TABLE builder.ai_reservations (
  id bigint GENERATED ALWAYS AS IDENTITY,
  owner_user_id uuid NOT NULL,
  day date NOT NULL,
  at timestamptz NOT NULL DEFAULT now(),
  purpose varchar(40) NOT NULL,
  correlation_id uuid,
  state varchar(10) NOT NULL DEFAULT 'reserved',
  usage_id bigint,
  call_id bigint,
  settled_at timestamptz,
  CONSTRAINT pk_ai_reservations PRIMARY KEY (id),
  CONSTRAINT fk_ai_reservations_owner_user_id_users FOREIGN KEY (owner_user_id)
    REFERENCES core.users (id) ON DELETE CASCADE,
  CONSTRAINT fk_ai_reservations_usage_id_usage FOREIGN KEY (usage_id)
    REFERENCES ai.usage (id) ON DELETE SET NULL,
  CONSTRAINT ck_ai_reservations_state CHECK (state IN ('reserved', 'sent', 'released')),
  CONSTRAINT ck_ai_reservations_purpose CHECK (purpose IN ('requirement_interpretation',
    'workflow_generation', 'capability_generation'))
)
"""
# call_id has no foreign key on purpose: the builder.ai_calls row is written in the caller's
# transaction and may roll back, while the reservation (the spend) stays.
INDEX = "CREATE INDEX ix_builder_ai_reservations_owner_day ON builder.ai_reservations (owner_user_id, day)"

FUNCTION = """
CREATE FUNCTION builder.ai_reservation_settle_once() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.state <> 'reserved'
     OR NEW.state = 'reserved'
     OR (to_jsonb(NEW) - 'state' - 'usage_id' - 'call_id' - 'settled_at') IS DISTINCT FROM
        (to_jsonb(OLD) - 'state' - 'usage_id' - 'call_id' - 'settled_at') THEN
    RAISE EXCEPTION 'AI reservation % is settled once, reserved -> sent | released', OLD.id
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END
$$
"""
TRIGGER = """
CREATE TRIGGER ai_reservations_settle_once BEFORE UPDATE ON builder.ai_reservations
  FOR EACH ROW EXECUTE FUNCTION builder.ai_reservation_settle_once()
"""

# Grants follow migration 0052 (and roles.sql): the role that can write
# trading.trading_signals is the app role; SELECT-only roles are read-only.
GRANTS = """
DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'builder', 'USAGE')
  LOOP
    IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
      EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON builder.ai_reservations FROM %I',
                     r.rolname);
      EXECUTE format('GRANT SELECT, INSERT ON builder.ai_reservations TO %I', r.rolname);
      EXECUTE format('GRANT UPDATE (state, usage_id, call_id, settled_at) '
                     'ON builder.ai_reservations TO %I', r.rolname);
      EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE builder.ai_reservations_id_seq TO %I',
                     r.rolname);
    ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
      EXECUTE format('GRANT SELECT ON builder.ai_reservations TO %I', r.rolname);
    END IF;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    for stmt in (TABLE, INDEX, FUNCTION, TRIGGER, GRANTS):
        op.execute(stmt)


def downgrade() -> None:
    n = op.get_bind().execute(sa.text("SELECT count(*) FROM builder.ai_reservations")).scalar()
    if n:
        raise RuntimeError(
            f"builder.ai_reservations holds {n} rows (the daily builder AI spend record); "
            "refusing to drop it"
        )
    op.execute("DROP TABLE builder.ai_reservations")
    op.execute("DROP FUNCTION builder.ai_reservation_settle_once()")
