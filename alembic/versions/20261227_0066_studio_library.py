"""Spasta Studio: the library of reusable media and templates (docs/54-studio.md).

- studio.library_items   files kept once per brand by their fingerprint, with rights and an expiry
                         date, and templates: one scene as data

Downgrade refuses while the library holds anything: it is the record of what may be used.

Revision ID: 0066
Revises: 0065
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0066"
down_revision: str | None = "0065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
T = "library_items"


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        T,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("brand_id", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("tags", postgresql.ARRAY(sa.String(40)), server_default="{}", nullable=False),
        sa.Column("path", sa.String(700), nullable=True),
        sa.Column("media_type", sa.String(80), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("bytes", sa.BigInteger(), nullable=True),
        sa.Column("mtime_ns", sa.BigInteger(), nullable=True),
        sa.Column("inode", sa.BigInteger(), nullable=True),
        sa.Column("media", postgresql.JSONB(), nullable=True),
        sa.Column("template", postgresql.JSONB(), nullable=True),
        sa.Column("rights", sa.String(16), nullable=False),
        sa.Column("license", sa.String(500), server_default="", nullable=False),
        sa.Column("attribution", sa.String(500), server_default="", nullable=False),
        sa.Column("license_expires", sa.Date(), nullable=True),
        sa.Column("shared", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("retired", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=True),
        sa.Column("recipe", postgresql.JSONB(), nullable=True),
        sa.Column("recipe_key", sa.String(64), nullable=True),
        sa.Column("origin", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.CheckConstraint(
            "kind IN ('footage', 'image', 'logo', 'music', 'sound_effect', 'model', 'blender', "
            "'motion', 'other', 'template')",
            name=op.f("ck_library_items_kind"),
        ),
        sa.CheckConstraint(
            "rights IN ('own', 'licensed', 'royalty_free', 'public_domain', 'cc_by', 'generated')",
            name=op.f("ck_library_items_rights"),
        ),
        sa.CheckConstraint(
            "rights <> 'cc_by' OR attribution <> ''", name=op.f("ck_library_items_attribution")
        ),
        sa.CheckConstraint(
            "(kind = 'template') = (template IS NOT NULL) AND "
            "(kind = 'template') = (path IS NULL) AND num_nulls(path, media_type, sha256, bytes, "
            "mtime_ns, inode) IN (0, 6)",
            name=op.f("ck_library_items_content"),
        ),
        sa.ForeignKeyConstraint(
            ["brand_id"], ["studio.brands.id"],
            name=op.f("fk_library_items_brand_id_brands"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["studio.library_items.id"],
            name=op.f("fk_library_items_source_id_library_items"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["core.users.id"],
            name=op.f("fk_library_items_created_by_users"), ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_library_items")),
        sa.UniqueConstraint("brand_id", "sha256", name="uq_library_items_brand_id_sha256"),
        schema=S,
    )  # fmt: skip
    op.create_index("ix_library_items_brand_kind", T, ["brand_id", "kind"], schema=S)
    op.create_index("ix_library_items_recipe", T, ["brand_id", "recipe_key"], schema=S)


def downgrade() -> None:
    found = sa.text("SELECT EXISTS (SELECT 1 FROM studio.library_items)")
    if op.get_bind().execute(found).scalar():
        raise RuntimeError("studio.library_items is not empty; refusing to drop it")
    op.drop_table(T, schema=S)
