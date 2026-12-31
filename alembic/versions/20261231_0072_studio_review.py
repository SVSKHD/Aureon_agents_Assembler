"""Spasta Studio: a person can send a version back (docs/54-studio.md, "Where every video stands").

- studio.projects.review  {revision, note, by, at}: changes a person asked for. Null: none.

A downgrade forgets the open requests. Nothing else depends on them.

Revision ID: 0072
Revises: 0071
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0072"
down_revision: str | None = "0071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "projects", sa.Column("review", postgresql.JSONB(), nullable=True), schema="studio"
    )


def downgrade() -> None:
    op.drop_column("projects", "review", schema="studio")
