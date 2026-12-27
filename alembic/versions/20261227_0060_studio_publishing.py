"""Spasta Studio publishing (docs/54-studio.md).

- studio.publications        one approved project going to one account: its state, slot, latest
                             sending time and result. A partial unique index allows one per
                             project and account that is not cancelled.
- studio.publication_events  its history; actor null = the worker.
- studio.media_grants        hashes of the short-lived URLs platforms fetch approved media from.

Table permissions come from the default privileges that 0059 set for this schema.
Downgrade refuses while a publication exists: it is the record of what was posted.

Revision ID: 0060
Revises: 0059
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"


def upgrade() -> None:
    op.create_table('publications',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=False),
    sa.Column('approval_id', sa.Uuid(), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('platform', sa.String(length=16), nullable=False),
    sa.Column('post_type', sa.String(length=16), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=16), server_default=sa.text("'scheduled'"), nullable=False),
    sa.Column('publish_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('idempotency_key', sa.String(length=160), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('job_id', sa.Uuid(), nullable=True),
    sa.Column('remote', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('attempts', sa.SmallInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('publishing_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('post_id', sa.String(length=128), nullable=True),
    sa.Column('permalink', sa.String(length=500), nullable=True),
    sa.Column('error_code', sa.String(length=64), nullable=True),
    sa.Column('error', sa.String(length=500), nullable=True),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status <> 'published' OR published_at IS NOT NULL", name=op.f('ck_publications_published')),
    sa.CheckConstraint("status <> 'publishing' OR publishing_at IS NOT NULL", name=op.f('ck_publications_publishing')),
    sa.CheckConstraint("status IN ('scheduled', 'processing', 'publishing', 'published', 'failed', 'missed', 'needs_review', 'cancelled')", name=op.f('ck_publications_status')),
    sa.CheckConstraint('expires_at > publish_at', name=op.f('ck_publications_expiry')),
    sa.ForeignKeyConstraint(['brand_id', 'account_id'], ['studio.social_accounts.brand_id', 'studio.social_accounts.id'], name='fk_publications_account', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['brand_id', 'approval_id'], ['studio.approvals.brand_id', 'studio.approvals.id'], name='fk_publications_approval', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['brand_id', 'project_id'], ['studio.projects.brand_id', 'studio.projects.id'], name='fk_publications_project', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['core.users.id'], name=op.f('fk_publications_created_by_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['job_id'], ['studio.jobs.id'], name=op.f('fk_publications_job_id_jobs'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_publications')),
    sa.UniqueConstraint('brand_id', 'idempotency_key', 'account_id', name='uq_publications_idempotency'),
    schema=S
    )
    op.create_index('ix_publications_brand_publish_at', 'publications', ['brand_id', 'publish_at'], unique=False, schema=S)
    op.create_index('ix_publications_open', 'publications', ['expires_at'], unique=False, schema=S, postgresql_where=sa.text("status IN ('scheduled','processing','publishing')"))
    op.create_index('uq_publications_post', 'publications', ['account_id', 'post_id'], unique=True, schema=S, postgresql_where=sa.text('post_id IS NOT NULL'))
    op.create_index('uq_publications_target', 'publications', ['brand_id', 'project_id', 'account_id'], unique=True, schema=S, postgresql_where=sa.text("status <> 'cancelled'"))
    op.create_table('media_grants',
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('publication_id', sa.Uuid(), nullable=False),
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=False),
    sa.Column('asset_id', sa.String(length=120), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name=op.f('ck_media_grants_token_hash')),
    sa.ForeignKeyConstraint(['brand_id', 'project_id', 'asset_id'], ['studio.assets.brand_id', 'studio.assets.project_id', 'studio.assets.id'], name='fk_media_grants_asset', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['publication_id'], ['studio.publications.id'], name=op.f('fk_media_grants_publication_id_publications'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('token_hash', name=op.f('pk_media_grants')),
    schema=S
    )
    op.create_index('ix_media_grants_expires', 'media_grants', ['expires_at'], unique=False, schema=S)
    op.create_table('publication_events',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('publication_id', sa.Uuid(), nullable=False),
    sa.Column('event', sa.String(length=40), nullable=False),
    sa.Column('actor', sa.Uuid(), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['actor'], ['core.users.id'], name=op.f('fk_publication_events_actor_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['publication_id'], ['studio.publications.id'], name=op.f('fk_publication_events_publication_id_publications'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_publication_events')),
    schema=S
    )
    op.create_index('ix_publication_events_publication', 'publication_events', ['publication_id', 'id'], unique=False, schema=S)


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM studio.publications)")).scalar():
        raise RuntimeError("studio.publications has rows; refusing to drop them")
    for table in ("media_grants", "publication_events", "publications"):
        op.drop_table(table, schema=S)
