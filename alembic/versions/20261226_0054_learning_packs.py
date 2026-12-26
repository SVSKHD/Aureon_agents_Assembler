"""Learning: prebuilt course packs and cancellable course jobs (docs/51-learning.md).

- learning.courses: `source` (custom | pack), `pack_id`, `pack_version`; one enrolment per pack
  per person; `run` also allows `typescript` (the app strips types and runs it in its sandbox).
- learning.course_jobs: `cancel_requested`; status `cancelled`.

Additive only. Downgrade refuses while any course came from a pack (it would lose which pack and
version a course follows) and drops the new columns otherwise.

Revision ID: 0054
Revises: 0053
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0054"
down_revision: str | None = "0053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "learning"


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.add_column("courses", sa.Column("source", sa.String(8), server_default="custom", nullable=False), schema=S)
    op.add_column("courses", sa.Column("pack_id", sa.String(64), nullable=True), schema=S)
    op.add_column("courses", sa.Column("pack_version", sa.String(16), nullable=True), schema=S)
    op.create_check_constraint(op.f("ck_courses_source"), "courses", _in("source", ("custom", "pack")), schema=S)
    op.drop_constraint(op.f("ck_courses_run"), "courses", schema=S, type_="check")
    op.create_check_constraint(op.f("ck_courses_run"), "courses", _in("run", ("javascript", "typescript", "none")), schema=S)
    op.create_unique_constraint("uq_courses_user_id_pack_id", "courses", ["user_id", "pack_id"], schema=S)
    op.add_column(
        "course_jobs", sa.Column("cancel_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False), schema=S
    )
    op.drop_constraint(op.f("ck_course_jobs_status"), "course_jobs", schema=S, type_="check")
    op.create_check_constraint(
        op.f("ck_course_jobs_status"), "course_jobs",
        _in("status", ("running", "needs_approval", "done", "failed", "cancelled")), schema=S,
    )  # fmt: skip


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT count(*) FROM learning.courses WHERE source = 'pack'")).scalar():
        raise RuntimeError("learning.courses has pack enrolments; refusing to drop their pack links")
    if bind.execute(sa.text("SELECT count(*) FROM learning.courses WHERE run = 'typescript'")).scalar():
        raise RuntimeError("learning.courses has TypeScript courses; refusing to narrow `run`")
    op.execute("UPDATE learning.course_jobs SET status = 'failed' WHERE status = 'cancelled'")
    op.drop_constraint(op.f("ck_course_jobs_status"), "course_jobs", schema=S, type_="check")
    op.create_check_constraint(
        op.f("ck_course_jobs_status"), "course_jobs", _in("status", ("running", "needs_approval", "done", "failed")), schema=S
    )
    op.drop_column("course_jobs", "cancel_requested", schema=S)
    op.drop_constraint("uq_courses_user_id_pack_id", "courses", schema=S, type_="unique")
    op.drop_constraint(op.f("ck_courses_run"), "courses", schema=S, type_="check")
    op.create_check_constraint(op.f("ck_courses_run"), "courses", _in("run", ("javascript", "none")), schema=S)
    op.drop_constraint(op.f("ck_courses_source"), "courses", schema=S, type_="check")
    op.drop_column("courses", "pack_version", schema=S)
    op.drop_column("courses", "pack_id", schema=S)
    op.drop_column("courses", "source", schema=S)
