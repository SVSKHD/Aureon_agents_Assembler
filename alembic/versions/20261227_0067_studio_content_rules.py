"""Spasta Studio: standing orders for new drafts (docs/54-studio.md, "Content plan").

- studio.content_rules   on these weekdays, ask Claude for one new draft from this brief, for at
                         most this much, until this day, on this person's authority

Downgrade refuses while a rule exists.

Revision ID: 0067
Revises: 0066
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0067"
down_revision: str | None = "0066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
T = "content_rules"


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        T,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("brand_id", sa.String(40), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("weekdays", postgresql.ARRAY(sa.SmallInteger()), nullable=False),
        sa.Column("local_time", sa.Time(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.Column("model", sa.String(64), nullable=True),
        sa.Column("max_usd", sa.Numeric(8, 2), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("authorized_by", sa.Uuid(), nullable=True),
        sa.Column("last_day", sa.Date(), nullable=True),
        sa.Column("last_job_id", sa.Uuid(), nullable=True),
        sa.Column("last_error", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.CheckConstraint(
            "cardinality(weekdays) BETWEEN 1 AND 7 AND weekdays <@ "
            "ARRAY[0,1,2,3,4,5,6]::smallint[]",
            name=op.f("ck_content_rules_weekdays"),
        ),
        sa.CheckConstraint("max_usd > 0", name=op.f("ck_content_rules_max_usd")),
        sa.ForeignKeyConstraint(
            ["brand_id"], ["studio.brands.id"],
            name=op.f("fk_content_rules_brand_id_brands"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["authorized_by"], ["core.users.id"],
            name=op.f("fk_content_rules_authorized_by_users"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["last_job_id"], ["studio.jobs.id"],
            name=op.f("fk_content_rules_last_job_id_jobs"), ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_content_rules")),
        sa.UniqueConstraint("brand_id", "name", name="uq_content_rules_brand_id_name"),
        schema=S,
    )  # fmt: skip


def downgrade() -> None:
    found = sa.text("SELECT EXISTS (SELECT 1 FROM studio.content_rules)")
    if op.get_bind().execute(found).scalar():
        raise RuntimeError("studio.content_rules is not empty; refusing to drop it")
    op.drop_table(T, schema=S)
