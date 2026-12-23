"""Phase 3 reserved revision for Workstream F (observability, runtime API, retention).

Reserved so parallel workstreams never collide on revision numbers. It is a no-op until
that workstream needs a schema change. The lead removes unused reserved revisions when
integrating (docs/platform/PHASE_3_CONTRACTS.md section 9).

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-24
"""

from collections.abc import Sequence

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
