"""Spasta Studio creative jobs (docs/54-studio.md).

- studio.creative_runs  one Claude job: who asked, why, its limits, and its tokens and cost. An
                        unknown cost is null and counts with the maximum.
- ai.usage              ck_usage_budget also accepts 'studio' (text suggestions through the
                        gateway), the 0052 way.

Table permissions come from the default privileges that 0059 set for this schema.
Downgrade refuses while a run exists: it is the record of what was spent.

Revision ID: 0061
Revises: 0060
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0061"
down_revision: str | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
CK = "ck_usage_budget"
OLD_BUDGETS = (
    "budget IN ('investments','business','chat','reserve','kratos','fitness','places','learning',"
    "'builder')"
)
NEW_BUDGETS = OLD_BUDGETS.replace("'builder')", "'builder','studio')")


def upgrade() -> None:
    op.create_table('creative_runs',
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('brand_id', sa.String(length=40), nullable=False),
    sa.Column('project_id', sa.String(length=120), nullable=True),
    sa.Column('job_id', sa.Uuid(), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('reason', sa.String(length=300), nullable=False),
    sa.Column('request', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('model', sa.String(length=64), nullable=False),
    sa.Column('max_turns', sa.Integer(), nullable=False),
    sa.Column('max_seconds', sa.Integer(), nullable=False),
    sa.Column('max_cost_usd', sa.Numeric(precision=10, scale=4), nullable=False),
    sa.Column('state', sa.String(length=16), server_default=sa.text("'reserved'"), nullable=False),
    sa.Column('outcome', sa.String(length=16), nullable=True),
    sa.Column('cost_usd', sa.Numeric(precision=14, scale=6), nullable=True),
    sa.Column('input_tokens', sa.BigInteger(), nullable=True),
    sa.Column('output_tokens', sa.BigInteger(), nullable=True),
    sa.Column('cache_read_tokens', sa.BigInteger(), nullable=True),
    sa.Column('cache_write_tokens', sa.BigInteger(), nullable=True),
    sa.Column('response_model', sa.String(length=64), nullable=True),
    sa.Column('error', sa.String(length=64), nullable=True),
    sa.Column('requested_by', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(state = 'ended') = (outcome IS NOT NULL)", name=op.f('ck_creative_runs_ended')),
    sa.CheckConstraint("kind IN ('project', 'parts', 'files')", name=op.f('ck_creative_runs_kind')),
    sa.CheckConstraint("outcome IN ('ok','error','unknown','not_run')", name=op.f('ck_creative_runs_outcome')),
    sa.CheckConstraint("state IN ('reserved','started','ended')", name=op.f('ck_creative_runs_state')),
    sa.CheckConstraint('cost_usd >= 0', name=op.f('ck_creative_runs_cost')),
    sa.CheckConstraint('max_turns > 0 AND max_seconds > 0 AND max_cost_usd > 0', name=op.f('ck_creative_runs_limits')),
    sa.ForeignKeyConstraint(['brand_id'], ['studio.brands.id'], name=op.f('fk_creative_runs_brand_id_brands'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['job_id'], ['studio.jobs.id'], name=op.f('fk_creative_runs_job_id_jobs'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['requested_by'], ['core.users.id'], name=op.f('fk_creative_runs_requested_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_creative_runs')),
    sa.UniqueConstraint('job_id', name=op.f('uq_creative_runs_job_id')),
    schema=S
    )
    op.create_index('ix_creative_runs_brand_created', 'creative_runs', ['brand_id', 'created_at'], unique=False, schema=S)
    op.create_index('ix_creative_runs_created', 'creative_runs', ['created_at'], unique=False, schema=S)
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    op.create_check_constraint(op.f(CK), "usage", NEW_BUDGETS, schema="ai")


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(sa.text("SELECT EXISTS (SELECT 1 FROM studio.creative_runs)")).scalar():
        raise RuntimeError("studio.creative_runs has rows; refusing to drop them")
    op.drop_table("creative_runs", schema=S)
    # Usage rows stay: they are what was spent. New ones must fit the old list again.
    op.execute(f"ALTER TABLE ai.usage DROP CONSTRAINT {CK}")
    op.execute(f"ALTER TABLE ai.usage ADD CONSTRAINT {CK} CHECK ({OLD_BUDGETS}) NOT VALID")
    if not db.execute(sa.text("SELECT EXISTS (SELECT 1 FROM ai.usage WHERE budget = 'studio')")).scalar():
        op.execute(f"ALTER TABLE ai.usage VALIDATE CONSTRAINT {CK}")
