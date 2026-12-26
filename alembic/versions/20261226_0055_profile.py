"""Profile: the public portfolio and career timeline (docs/53-profile.md).

- profile.profiles  draft + published document per profile handle, optimistic `version`.
- profile.images    uploaded photos and logos (content-addressed per profile).

The old portfolio (public.portfolio_profiles, edited by the dev01 app) is converted on first
read by app/services/profile.py (`ensure_primary`), not here, so this migration holds no
application logic. Downgrade refuses while a profile exists (it would lose its edits).

Revision ID: 0055
Revises: 0054
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0055"
down_revision: str | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "profile"

GRANTS = """
DO $$
DECLARE
  r record;
  s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['profile'] LOOP
    CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
    FOR r IN
      SELECT rolname FROM pg_roles
      WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
        AND has_schema_privilege(oid, 'trading', 'USAGE')
    LOOP
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, r.rolname);
      IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
                       s, r.rolname);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT USAGE, SELECT ON SEQUENCES TO %I', s, r.rolname);
      ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO %I',
                       s, r.rolname);
      END IF;
    END LOOP;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS profile")
    op.create_table(
        "profiles",
        sa.Column("handle", sa.String(40), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("draft", JSONB(), nullable=False),
        sa.Column("published", JSONB(), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("source", sa.String(16), server_default=sa.text("'new'"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.CheckConstraint("handle ~ '^[a-z0-9][a-z0-9-]{1,39}$'", name=op.f("ck_profiles_handle")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_profiles_version")),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["core.users.id"],
            name=op.f("fk_profiles_updated_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("handle", name=op.f("pk_profiles")),
        schema=S,
    )
    op.create_index(
        "uq_profiles_primary",
        "profiles",
        ["is_primary"],
        unique=True,
        schema=S,
        postgresql_where=sa.text("is_primary"),
    )
    op.create_table(
        "images",
        sa.Column("handle", sa.String(40), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content_type", sa.String(16), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_images_sha256")),
        sa.CheckConstraint(
            "content_type IN ('image/png', 'image/jpeg', 'image/webp', 'image/gif')",
            name=op.f("ck_images_type"),
        ),
        sa.ForeignKeyConstraint(
            ["handle"],
            ["profile.profiles.handle"],
            name=op.f("fk_images_handle_profiles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("handle", "sha256", name=op.f("pk_images")),
        schema=S,
    )
    op.execute(GRANTS)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT count(*) FROM profile.profiles")).scalar():
        raise RuntimeError("profile.profiles has profiles; refusing to drop them")
    op.drop_table("images", schema=S)
    op.drop_index("uq_profiles_primary", "profiles", schema=S)
    op.drop_table("profiles", schema=S)
    op.execute("DROP SCHEMA IF EXISTS profile")
