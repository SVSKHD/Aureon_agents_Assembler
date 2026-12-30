"""Spasta Studio: projects that follow the content of a production folder (docs/54-studio.md).

- studio.content_items.project_id  the project that follows this content
- studio.content_items.synced      what the project last took from it

A downgrade forgets which project follows what. The projects and their files stay.

Revision ID: 0071
Revises: 0070
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0071"
down_revision: str | None = "0070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S, T = "studio", "content_items"


def upgrade() -> None:
    op.add_column(T, sa.Column("project_id", sa.String(120), nullable=True), schema=S)
    op.add_column(
        T, sa.Column("synced", postgresql.JSONB(), server_default="{}", nullable=False), schema=S
    )
    op.create_foreign_key(
        "fk_content_items_project", T, "projects", ["brand_id", "project_id"], ["brand_id", "id"],
        source_schema=S, referent_schema=S, ondelete="RESTRICT",
    )  # fmt: skip
    op.create_index(
        "uq_content_items_project", T, ["brand_id", "project_id"], unique=True, schema=S,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_index("uq_content_items_project", T, schema=S)
    op.drop_constraint("fk_content_items_project", T, schema=S, type_="foreignkey")
    op.drop_column(T, "synced", schema=S)
    op.drop_column(T, "project_id", schema=S)
