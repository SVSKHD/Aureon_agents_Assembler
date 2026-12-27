"""Spasta Studio: which media files have a checked copy on another disk (docs/54-studio.md).

- studio.media_copies   one row per file content (SHA-256) in the backup folder: when it was
                        copied, last read back, and last restored as a test

The rows describe files outside the database, so a downgrade only forgets them; the copies stay
and the next run finds them again.

Revision ID: 0068
Revises: 0067
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0068"
down_revision: str | None = "0067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
T = "media_copies"


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        T,
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("copied_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.String(64), nullable=True),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_media_copies_sha256")),
        sa.PrimaryKeyConstraint("sha256", name=op.f("pk_media_copies")),
        schema=S,
    )


def downgrade() -> None:
    op.drop_table(T, schema=S)
