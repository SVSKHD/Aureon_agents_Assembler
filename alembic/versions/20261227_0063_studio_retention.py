"""Spasta Studio retention (docs/54-studio.md).

- studio.brands.retention_days    archive videos this long after the last post; null = never
- studio.projects.keep_media      retention leaves this project alone
- studio.assets.quarantined_at    the file is under archive/; ck_assets_purged: only an archived
                                  file can be deleted

Downgrade refuses while files are archived: the old code would look for them in their old place.

Revision ID: 0063
Revises: 0062
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"


def upgrade() -> None:
    op.add_column("brands", sa.Column("retention_days", sa.SmallInteger(), nullable=True), schema=S)
    op.create_check_constraint(
        op.f("ck_brands_retention"), "brands", "retention_days BETWEEN 7 AND 3650", schema=S
    )
    op.add_column(
        "projects",
        sa.Column("keep_media", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        schema=S,
    )
    op.add_column(
        "assets", sa.Column("quarantined_at", sa.DateTime(timezone=True), nullable=True), schema=S
    )
    op.create_check_constraint(
        op.f("ck_assets_purged"),
        "assets",
        "purged_at IS NULL OR (quarantined_at IS NOT NULL AND quarantined_at < purged_at)",
        schema=S,
    )


def downgrade() -> None:
    db = op.get_bind()
    archived = "SELECT EXISTS (SELECT 1 FROM studio.assets WHERE quarantined_at IS NOT NULL)"
    if db.execute(sa.text(archived)).scalar():
        raise RuntimeError("studio.assets has archived files; restore them first")
    op.drop_constraint(op.f("ck_assets_purged"), "assets", schema=S, type_="check")
    op.drop_column("assets", "quarantined_at", schema=S)
    op.drop_column("projects", "keep_media", schema=S)
    op.drop_constraint(op.f("ck_brands_retention"), "brands", schema=S, type_="check")
    op.drop_column("brands", "retention_days", schema=S)
