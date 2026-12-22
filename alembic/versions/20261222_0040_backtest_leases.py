"""Durable backtest claims (Phase 1 stabilization, docs/ops/phase1-stabilization-runbook.md).

trading.backtest_runs gets a lease, like orch.tasks (0036):

- `lease_owner` (worker id), `lease_expires_at` (renewed while the run executes),
  `heartbeat_at` (last renewal) and `attempts` (claims so far, >= 0).
- A partial index on `lease_expires_at WHERE status = 'running'` for the stale-run sweep.

Additive only: no status values change, existing rows keep NULL leases (the sweep treats a
`running` row with no lease, started longer ago than the lease, as expired). No grants are
needed: new columns inherit the table's privileges.

Downgrade drops the columns, the index and the check (lease history is lost; runs are kept).

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "trading"
T = "backtest_runs"
IX = "ix_trading_backtest_runs_running_lease"
CK = "ck_backtest_runs_attempts"


def upgrade() -> None:
    op.add_column(T, sa.Column("lease_owner", sa.String(64)), schema=S)
    op.add_column(T, sa.Column("lease_expires_at", sa.DateTime(timezone=True)), schema=S)
    op.add_column(T, sa.Column("heartbeat_at", sa.DateTime(timezone=True)), schema=S)
    op.add_column(
        T, sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"), schema=S
    )
    op.create_check_constraint(CK, T, "attempts >= 0", schema=S)
    op.create_index(
        IX,
        T,
        ["lease_expires_at"],
        schema=S,
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index(IX, table_name=T, schema=S)
    op.drop_constraint(CK, T, type_="check", schema=S)
    op.drop_column(T, "attempts", schema=S)
    op.drop_column(T, "heartbeat_at", schema=S)
    op.drop_column(T, "lease_expires_at", schema=S)
    op.drop_column(T, "lease_owner", schema=S)
