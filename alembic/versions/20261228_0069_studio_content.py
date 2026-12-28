"""Spasta Studio: content that already exists on the server (docs/54-studio.md).

- studio.content_items   videos and projects in production folders outside Studio: where the files
                         are, their fingerprints, the posts made of them and their numbers
- studio.projects.labels topic, format and hook, for comparing posts

Downgrade refuses while either holds anything: scanned numbers can outlive the files they came from.

Revision ID: 0069
Revises: 0068
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0069"
down_revision: str | None = "0068"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
T = "content_items"


def upgrade() -> None:
    now = sa.text("now()")
    op.add_column(
        "projects",
        sa.Column("labels", postgresql.JSONB(), server_default="{}", nullable=False),
        schema=S,
    )
    op.create_table(
        T,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("brand_id", sa.String(40), nullable=False),
        sa.Column("source_key", sa.String(700), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("caption", sa.Text(), server_default="", nullable=False),
        sa.Column("labels", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("seconds", sa.Float(), nullable=True),
        sa.Column("files", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("files_left_out", sa.Integer(), server_default="0", nullable=False),
        sa.Column("video_sha256", sa.String(64), nullable=True),
        sa.Column("posts", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("readings", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("missing", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.CheckConstraint(
            "video_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_content_items_video_sha256")
        ),
        sa.ForeignKeyConstraint(
            ["brand_id"], ["studio.brands.id"],
            name=op.f("fk_content_items_brand_id_brands"), ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_content_items")),
        sa.UniqueConstraint("brand_id", "source_key", name="uq_content_items_brand_id_source_key"),
        schema=S,
    )  # fmt: skip
    op.create_index("ix_content_items_video", T, ["brand_id", "video_sha256"], schema=S)


def downgrade() -> None:
    found = sa.text(
        "SELECT EXISTS (SELECT 1 FROM studio.content_items) OR "
        "EXISTS (SELECT 1 FROM studio.projects WHERE labels <> '{}')"
    )
    if op.get_bind().execute(found).scalar():
        raise RuntimeError("studio.content_items or project labels are in use; refusing to drop")
    op.drop_table(T, schema=S)
    op.drop_column("projects", "labels", schema=S)
