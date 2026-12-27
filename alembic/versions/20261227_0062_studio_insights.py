"""Spasta Studio calendar and insights (docs/54-studio.md).

- studio.posting_slots     the weekly times a brand plans to fill (a plan, never a post)
- studio.post_insights     what a platform reported for a post, and when
- studio.account_insights  followers per day, and an account's numbers per week
- studio.weekly_reports    one report per brand and week
- insights_* columns       when a post or account is read next, and how often that failed

Table permissions come from the default privileges that 0059 set for this schema.
Downgrade refuses while there are readings: platforms do not give past ones again.

Revision ID: 0062
Revises: 0061
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
READINGS = ("weekly_reports", "account_insights", "post_insights")
COLUMNS = ("insights_error", "insights_failures", "insights_next_at")


def upgrade() -> None:
    op.create_table('weekly_reports',
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('week_start', sa.Date(), nullable=False),
    sa.Column('report', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('final', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('extract(isodow FROM week_start) = 1', name=op.f('ck_weekly_reports_monday')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_weekly_reports_brand_id_brands'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('brand_id', 'week_start', name=op.f('pk_weekly_reports')),
    schema=S
    )
    op.create_table('posting_slots',
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('platform', sa.String(length=16), nullable=False),
    sa.Column('weekday', sa.SmallInteger(), nullable=False),
    sa.Column('local_time', sa.Time(), nullable=False),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("platform IN ('instagram', 'youtube', 'threads')", name=op.f('ck_posting_slots_platform')),
    sa.CheckConstraint('weekday BETWEEN 0 AND 6', name=op.f('ck_posting_slots_weekday')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_posting_slots_brand_id_brands'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by'], ['core.users.id'], name=op.f('fk_posting_slots_created_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('brand_id', 'platform', 'weekday', 'local_time', name=op.f('pk_posting_slots')),
    schema=S
    )
    op.create_table('account_insights',
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('starts_on', sa.Date(), nullable=False),
    sa.Column('ends_on', sa.Date(), nullable=False),
    sa.Column('metrics', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('ends_on >= starts_on', name=op.f('ck_account_insights_days')),
    sa.ForeignKeyConstraint(['account_id'], ['studio.social_accounts.id'], name=op.f('fk_account_insights_account_id_social_accounts'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('account_id', 'starts_on', 'ends_on', name=op.f('pk_account_insights')),
    schema=S
    )
    op.create_table('post_insights',
    sa.Column('publication_id', sa.Uuid(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('metrics', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.ForeignKeyConstraint(['publication_id'], ['studio.publications.id'], name=op.f('fk_post_insights_publication_id_publications'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('publication_id', 'observed_at', name=op.f('pk_post_insights')),
    schema=S
    )
    op.add_column('publications', sa.Column('insights_next_at', sa.DateTime(timezone=True), nullable=True), schema=S)
    op.add_column('publications', sa.Column('insights_failures', sa.SmallInteger(), server_default=sa.text('0'), nullable=False), schema=S)
    op.add_column('publications', sa.Column('insights_error', sa.String(length=64), nullable=True), schema=S)
    op.add_column('social_accounts', sa.Column('insights_next_at', sa.DateTime(timezone=True), nullable=True), schema=S)
    op.add_column('social_accounts', sa.Column('insights_failures', sa.SmallInteger(), server_default=sa.text('0'), nullable=False), schema=S)
    op.add_column('social_accounts', sa.Column('insights_error', sa.String(length=64), nullable=True), schema=S)


def downgrade() -> None:
    db = op.get_bind()
    for t in READINGS:
        if db.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM studio.{t})")).scalar():
            raise RuntimeError(f"studio.{t} has rows; refusing to drop them")
    for t in ("publications", "social_accounts"):
        for c in COLUMNS:
            op.drop_column(t, c, schema=S)
    for t in (*READINGS, "posting_slots"):
        op.drop_table(t, schema=S)
