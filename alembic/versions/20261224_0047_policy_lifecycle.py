"""Phase 3 reserved revision for Workstreams D+E (policy, lifecycle, approvals).

Reserved so parallel workstreams never collide on revision numbers. It is a no-op until
that workstream needs a schema change. The lead removes unused reserved revisions when
integrating (docs/platform/PHASE_3_CONTRACTS.md section 9).

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-24
"""

from collections.abc import Sequence

revision: str = "0047"
down_revision: str | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
