"""Spasta Studio: brands, permissions, projects, approvals and jobs (docs/54-studio.md).

- studio.brands           MotionDozze, SVSKHD, SevenHills Tirupati (seeded). Never Aquakart.
- studio.brand_grants     per person and brand; empty after this migration, so nobody has access
                          until an administrator grants it.
- studio.social_accounts  publishing destinations, credentials encrypted.
- studio.projects, assets, revisions, approvals, jobs.

0056-0058 are taken by the open Phase 5 pull requests. If they merge first, set down_revision to
the new head (docs/ops/migration-coordination.md); nothing here depends on them.
Downgrade refuses while a project, account or job exists.

Revision ID: 0059
Revises: 0055
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0059"
down_revision: str | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
TABLES = (
    "jobs", "approvals", "revisions", "assets", "projects", "social_accounts", "brand_grants",
    "brands",
)  # fmt: skip
GRANTS = """
DO $$
DECLARE
  r record;
  s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['studio'] LOOP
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
    op.execute("CREATE SCHEMA IF NOT EXISTS studio")
    op.create_table('brands',
    sa.Column('id', sa.String(length=40), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("id ~ '^[a-z][a-z0-9]{1,39}$' AND id NOT LIKE 'aqua%'", name=op.f('ck_brands_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_brands')),
    schema=S
    )
    op.create_table('brand_grants',
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('capabilities', postgresql.ARRAY(sa.String(length=16)), nullable=False),
    sa.Column('granted_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("capabilities <@ ARRAY['view','edit','approve','publish','connect']::varchar[] AND 'view' = ANY(capabilities)", name=op.f('ck_brand_grants_capabilities')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_brand_grants_brand_id_brands'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['granted_by'], ['core.users.id'], name=op.f('fk_brand_grants_granted_by_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['core.users.id'], name=op.f('fk_brand_grants_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('brand_id', 'user_id', name=op.f('pk_brand_grants')),
    schema=S
    )
    op.create_table('jobs',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=True),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('idempotency_key', sa.String(length=160), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('status', sa.String(length=16), server_default=sa.text("'queued'"), nullable=False),
    sa.Column('priority', sa.SmallInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('run_after', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('attempts', sa.SmallInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('max_attempts', sa.SmallInteger(), server_default=sa.text('3'), nullable=False),
    sa.Column('on_lease_loss', sa.String(length=8), server_default=sa.text("'retry'"), nullable=False),
    sa.Column('cancel_requested', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('progress', sa.SmallInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('lease_owner', sa.String(length=80), nullable=True),
    sa.Column('lease_token', sa.Uuid(), nullable=True),
    sa.Column('locked_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('error_code', sa.String(length=64), nullable=True),
    sa.Column('error', sa.String(length=500), nullable=True),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(status = 'running') = (lease_token IS NOT NULL AND locked_until IS NOT NULL)", name=op.f('ck_jobs_lease')),
    sa.CheckConstraint("on_lease_loss IN ('retry','review')", name=op.f('ck_jobs_lease_loss')),
    sa.CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'needs_review')", name=op.f('ck_jobs_status')),
    sa.CheckConstraint('progress BETWEEN 0 AND 100', name=op.f('ck_jobs_progress')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_jobs_brand_id_brands'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['core.users.id'], name=op.f('fk_jobs_created_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_jobs')),
    sa.UniqueConstraint('brand_id', 'kind', 'idempotency_key', name='uq_jobs_idempotency'),
    schema=S
    )
    op.create_index('ix_jobs_brand_created', 'jobs', ['brand_id', 'created_at'], unique=False, schema=S)
    op.create_index('ix_jobs_due', 'jobs', ['kind', 'run_after'], unique=False, schema=S, postgresql_where=sa.text("status = 'queued'"))
    op.create_index('ix_jobs_running', 'jobs', ['kind'], unique=False, schema=S, postgresql_where=sa.text("status = 'running'"))
    op.create_table('projects',
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('id', sa.String(length=120), nullable=False),
    sa.Column('folder', sa.String(length=100), nullable=True),
    sa.Column('import_hash', sa.String(length=64), nullable=True),
    sa.Column('state', sa.String(length=16), server_default=sa.text("'active'"), nullable=False),
    sa.Column('current_revision', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$'", name=op.f('ck_projects_id')),
    sa.CheckConstraint("state IN ('active','archived')", name=op.f('ck_projects_state')),
    sa.CheckConstraint('current_revision >= 1', name=op.f('ck_projects_revision')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_projects_brand_id_brands'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['core.users.id'], name=op.f('fk_projects_created_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('brand_id', 'id', name=op.f('pk_projects')),
    sa.UniqueConstraint('brand_id', 'folder', name='uq_projects_brand_id_folder'),
    schema=S
    )
    op.create_index('ix_projects_brand_updated', 'projects', ['brand_id', 'updated_at'], unique=False, schema=S)
    op.create_table('social_accounts',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('platform', sa.String(length=16), nullable=False),
    sa.Column('external_id', sa.String(length=128), nullable=False),
    sa.Column('username', sa.String(length=128), nullable=False),
    sa.Column('status', sa.String(length=20), server_default=sa.text("'connected'"), nullable=False),
    sa.Column('credentials_encrypted', sa.Text(), nullable=True),
    sa.Column('scopes', postgresql.ARRAY(sa.String(length=80)), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('token_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error_code', sa.String(length=64), nullable=True),
    sa.Column('connected_by', sa.Uuid(), nullable=True),
    sa.Column('connected_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("platform IN ('instagram', 'youtube', 'threads')", name=op.f('ck_social_accounts_platform')),
    sa.CheckConstraint("status <> 'disconnected' OR credentials_encrypted IS NULL", name=op.f('ck_social_accounts_credentials')),
    sa.CheckConstraint("status IN ('connected','needs_reconnect','disconnected')", name=op.f('ck_social_accounts_status')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_social_accounts_brand_id_brands'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['connected_by'], ['core.users.id'], name=op.f('fk_social_accounts_connected_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_social_accounts')),
    sa.UniqueConstraint('brand_id', 'id', name='uq_social_accounts_brand_id_id'),
    schema=S
    )
    op.create_index('uq_social_accounts_external', 'social_accounts', ['platform', 'external_id'], unique=True, schema=S, postgresql_where=sa.text("status <> 'disconnected'"))
    op.create_table('assets',
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=False),
    sa.Column('id', sa.String(length=120), nullable=False),
    sa.Column('path', sa.String(length=700), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('origin', sa.String(length=16), server_default=sa.text("'import'"), nullable=False),
    sa.Column('media_type', sa.String(length=80), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('bytes', sa.BigInteger(), nullable=False),
    sa.Column('mtime_ns', sa.BigInteger(), nullable=False),
    sa.Column('inode', sa.BigInteger(), nullable=False),
    sa.Column('license', sa.String(length=500), server_default=sa.text("''"), nullable=False),
    sa.Column('attribution', sa.String(length=500), server_default=sa.text("''"), nullable=False),
    sa.Column('visual_hash', sa.String(length=64), nullable=True),
    sa.Column('meta', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('purged_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$'", name=op.f('ck_assets_id')),
    sa.CheckConstraint("origin IN ('import', 'upload', 'generated', 'render')", name=op.f('ck_assets_origin')),
    sa.CheckConstraint("role IN ('original_video', 'cover', 'caption', 'scene', 'image', 'narration', 'music', 'sound_effect', 'model', 'source', 'export', 'proxy', 'other')", name=op.f('ck_assets_role')),
    sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f('ck_assets_sha256')),
    sa.CheckConstraint('bytes > 0', name=op.f('ck_assets_bytes')),
    sa.ForeignKeyConstraint(['brand_id', 'project_id'], ['studio.projects.brand_id', 'studio.projects.id'], name='fk_assets_project', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['core.users.id'], name=op.f('fk_assets_created_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('brand_id', 'project_id', 'id', name=op.f('pk_assets')),
    schema=S
    )
    op.create_index('ix_assets_sha256', 'assets', ['brand_id', 'sha256'], unique=False, schema=S)
    op.create_table('revisions',
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('caption', sa.Text(), server_default=sa.text("''"), nullable=False),
    sa.Column('video_asset_id', sa.String(length=120), nullable=True),
    sa.Column('cover_asset_id', sa.String(length=120), nullable=True),
    sa.Column('timeline', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('timeline_validation', sa.String(length=32), nullable=False),
    sa.Column('frame_edit', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('render_required', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('asset_hashes', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('visual_hash', sa.String(length=64), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.Column('note', sa.String(length=300), server_default=sa.text("''"), nullable=False),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('number >= 1', name=op.f('ck_revisions_number')),
    sa.ForeignKeyConstraint(['brand_id', 'project_id'], ['studio.projects.brand_id', 'studio.projects.id'], name='fk_revisions_project', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['core.users.id'], name=op.f('fk_revisions_created_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('brand_id', 'project_id', 'number', name=op.f('pk_revisions')),
    schema=S
    )
    op.create_table('approvals',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('artifact', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('artifact_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=16), server_default=sa.text("'active'"), nullable=False),
    sa.Column('approved_by', sa.Uuid(), nullable=True),
    sa.Column('approved_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('ended_by', sa.Uuid(), nullable=True),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ended_reason', sa.String(length=64), nullable=True),
    sa.CheckConstraint("(status = 'active') = (ended_at IS NULL)", name=op.f('ck_approvals_ended')),
    sa.CheckConstraint("status IN ('active','invalidated','withdrawn')", name=op.f('ck_approvals_status')),
    sa.ForeignKeyConstraint(['approved_by'], ['core.users.id'], name=op.f('fk_approvals_approved_by_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['brand_id', 'project_id', 'revision'], ['studio.revisions.brand_id', 'studio.revisions.project_id', 'studio.revisions.number'], name='fk_approvals_revision', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['ended_by'], ['core.users.id'], name=op.f('fk_approvals_ended_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_approvals')),
    sa.UniqueConstraint('brand_id', 'id', name='uq_approvals_brand_id_id'),
    schema=S
    )
    op.create_index('uq_approvals_active', 'approvals', ['brand_id', 'project_id'], unique=True, schema=S, postgresql_where=sa.text("status = 'active'"))
    op.execute(
        "INSERT INTO studio.brands (id, name) VALUES ('motiondozze', 'MotionDozze'), "
        "('svskhd', 'SVSKHD'), ('sevenhills', 'SevenHills Tirupati')"
    )
    op.execute(GRANTS)


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("projects", "social_accounts", "jobs"):
        if bind.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM studio.{table})")).scalar():  # noqa: S608
            raise RuntimeError(f"studio.{table} has rows; refusing to drop them")
    for table in TABLES:
        op.drop_table(table, schema=S)
    op.execute("DROP SCHEMA IF EXISTS studio")
