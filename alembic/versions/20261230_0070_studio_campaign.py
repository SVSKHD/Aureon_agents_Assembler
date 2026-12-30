"""Spasta Studio: schedules and production outside Studio (docs/54-studio.md).

- studio.content_items    stage, scheduled_at, schedule and details, as the production folder says
- studio.content_sources  the last look at each production folder and render queue

Everything here is read again from the folders, so a downgrade only forgets it.

Revision ID: 0070
Revises: 0069
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0070"
down_revision: str | None = "0069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
ITEMS, T = "content_items", "content_sources"


def upgrade() -> None:
    json = postgresql.JSONB()
    for column in (
        sa.Column("stage", sa.String(20), nullable=True),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("schedule", json, server_default="[]", nullable=False),
        sa.Column("details", json, server_default="{}", nullable=False),
    ):
        op.add_column(ITEMS, column, schema=S)
    op.create_index("ix_content_items_scheduled", ITEMS, ["brand_id", "scheduled_at"], schema=S)
    now = sa.text("now()")
    op.create_table(
        T,
        sa.Column("brand_id", sa.String(40), nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("available", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("status", json, server_default="{}", nullable=False),
        sa.ForeignKeyConstraint(
            ["brand_id"], ["studio.brands.id"],
            name=op.f("fk_content_sources_brand_id_brands"), ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("brand_id", "name", name=op.f("pk_content_sources")),
        schema=S,
    )  # fmt: skip


def downgrade() -> None:
    op.drop_table(T, schema=S)
    op.drop_index("ix_content_items_scheduled", ITEMS, schema=S)
    for name in ("details", "schedule", "scheduled_at", "stage"):
        op.drop_column(ITEMS, name, schema=S)
