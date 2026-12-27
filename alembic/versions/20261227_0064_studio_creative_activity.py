"""Spasta Studio: what a creative job has done so far (docs/54-studio.md).

- studio.creative_runs.activity    turns, tool calls and tokens the runner counted

Revision ID: 0064
Revises: 0063
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0064"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"


def upgrade() -> None:
    op.add_column(
        "creative_runs", sa.Column("activity", postgresql.JSONB(), nullable=True), schema=S
    )


def downgrade() -> None:
    op.drop_column("creative_runs", "activity", schema=S)
