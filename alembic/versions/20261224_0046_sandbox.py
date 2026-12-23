"""Phase 3 reserved revision for Workstream A (sandbox runtime).

Reserved so parallel workstreams never collide on revision numbers. It is a no-op until
that workstream needs a schema change. The lead removes unused reserved revisions when
integrating (docs/platform/PHASE_3_CONTRACTS.md section 9).

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-24
"""

from collections.abc import Sequence

revision: str = "0046"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
