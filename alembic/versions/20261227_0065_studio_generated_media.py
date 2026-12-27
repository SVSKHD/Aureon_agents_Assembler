"""Spasta Studio: pictures by OpenAI and narration in segments (docs/54-studio.md).

- studio.creative_runs.kind   also 'image' and 'narration'
- studio.brands.voice         the brand's narrator

Downgrade refuses while a run of a new kind exists: it is the record of what was spent.

Revision ID: 0065
Revises: 0064
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0065"
down_revision: str | None = "0064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "studio"
CK = "ck_creative_runs_kind"
OLD = "kind IN ('project', 'parts', 'files')"
NEW = "kind IN ('project', 'parts', 'files', 'narration', 'image')"


def _kinds(check: str) -> None:
    op.drop_constraint(op.f(CK), "creative_runs", schema=S, type_="check")
    op.create_check_constraint(op.f(CK), "creative_runs", check, schema=S)


def upgrade() -> None:
    op.add_column("brands", sa.Column("voice", postgresql.JSONB(), nullable=True), schema=S)
    _kinds(NEW)


def downgrade() -> None:
    new = "SELECT EXISTS (SELECT 1 FROM studio.creative_runs WHERE kind IN ('image', 'narration'))"
    if op.get_bind().execute(sa.text(new)).scalar():
        raise RuntimeError("studio.creative_runs has picture or narration runs; refusing")
    _kinds(OLD)
    op.drop_column("brands", "voice", schema=S)
