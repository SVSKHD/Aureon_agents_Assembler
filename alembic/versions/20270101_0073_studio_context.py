"""Spasta Studio: what a project knows about itself, and who works on it (docs/59-studio-context.md).

- studio.project_context  brief, research, direction, shots, graphics, notes; every version stays
- studio.brand_context    the same for a brand: identity, voice, music, strategy, formats, skills
- studio.agent_tasks      work of an AI agent: steps, checkpoint, tokens; can be paused and resumed
- studio.corrections      what a person asked to be corrected, and what became of it
- studio.revisions.task_id  the agent task that made a revision; null: a person

Only additions: the code before this one runs on the new schema. A downgrade is refused while
there is anything in the new tables.

Revision ID: 0073
Revises: 0072
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0073"
down_revision: str | None = "0072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# While the new tables are empty, as right after a release, a failed deployment goes back by itself.
ROLLBACK_SAFETY = "keep_data"
ROLLBACK_TESTED_BY = "tests/test_studio_migration_db.py"

S = "studio"
TABLES = ("corrections", "project_context", "brand_context", "agent_tasks")


def _user(name: str = "created_by") -> sa.Column[object]:
    return sa.Column(
        name, sa.Uuid(), sa.ForeignKey("core.users.id", ondelete="SET NULL"), nullable=True
    )


def _at(name: str = "created_at") -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _json(name: str, default: str | None = None) -> sa.Column[object]:
    return sa.Column(name, postgresql.JSONB(), server_default=default, nullable=default is None)


def _project(name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["brand_id", "project_id"], [f"{S}.projects.brand_id", f"{S}.projects.id"],
        name=name, ondelete="RESTRICT",
    )  # fmt: skip


def upgrade() -> None:
    op.create_table(
        "agent_tasks",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("brand_id", sa.String(40), nullable=False),
        sa.Column("project_id", sa.String(120), nullable=False),
        sa.Column("agent", sa.String(80), nullable=False),
        sa.Column("goal", sa.String(2000), nullable=False),
        sa.Column("status", sa.String(16), server_default="working", nullable=False),
        _json("scene_ids"),
        _json("steps", "[]"),
        _json("checkpoint"),
        sa.Column("sessions", sa.Integer(), server_default="1", nullable=False),
        sa.Column("first_revision", sa.Integer(), nullable=False),
        sa.Column("last_revision", sa.Integer(), nullable=False),
        sa.Column("edits", sa.Integer(), server_default="0", nullable=False),
        _json("usage", "{}"),
        sa.Column("result", sa.String(2000), nullable=True),
        _user(),
        _user("stopped_by"),
        _at(),
        _at("updated_at"),
        _at("seen_at"),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        _project("fk_agent_tasks_project"),
        sa.CheckConstraint(
            "status IN ('working','paused','done','failed','cancelled')", name="status"
        ),
        sa.CheckConstraint(
            "(status IN ('done','failed','cancelled')) = (ended_at IS NOT NULL)", name="ended"
        ),
        schema=S,
    )
    op.create_index(
        "ix_agent_tasks_project", "agent_tasks", ["brand_id", "project_id", "created_at"], schema=S
    )
    op.create_index("ix_agent_tasks_updated", "agent_tasks", ["brand_id", "updated_at"], schema=S)
    task = "studio.agent_tasks.id"
    op.create_table(
        "project_context",
        sa.Column("brand_id", sa.String(40), primary_key=True),
        sa.Column("project_id", sa.String(120), primary_key=True),
        sa.Column("section", sa.String(16), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column("task_id", sa.Uuid(), sa.ForeignKey(task, ondelete="SET NULL"), nullable=True),
        _user(),
        _at(),
        _project("fk_project_context_project"),
        sa.CheckConstraint("version >= 1", name="version"),
        schema=S,
    )
    op.create_index(
        "ix_project_context_created", "project_context", ["brand_id", "created_at"], schema=S
    )
    op.create_table(
        "brand_context",
        sa.Column(
            "brand_id", sa.String(40),
            sa.ForeignKey("studio.brands.id", ondelete="RESTRICT"), primary_key=True,
        ),
        sa.Column("section", sa.String(16), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        _user(),
        _at(),
        sa.CheckConstraint("version >= 1", name="version"),
        schema=S,
    )  # fmt: skip
    op.create_table(
        "corrections",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("brand_id", sa.String(40), nullable=False),
        sa.Column("project_id", sa.String(120), nullable=False),
        sa.Column("request", sa.String(1000), nullable=False),
        sa.Column("how", sa.String(16), nullable=False),
        sa.Column("state", sa.String(16), server_default="applied", nullable=False),
        sa.Column("result", sa.String(1000), server_default="", nullable=False),
        sa.Column("scene_id", sa.String(120), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=True),
        sa.Column("task_id", sa.Uuid(), sa.ForeignKey(task, ondelete="SET NULL"), nullable=True),
        _user(),
        _at(),
        _at("updated_at"),
        _project("fk_corrections_project"),
        sa.CheckConstraint("how IN ('rule','person','agent')", name="how"),
        sa.CheckConstraint("state IN ('open','applied','taken_back')", name="state"),
        schema=S,
    )
    op.create_index(
        "ix_corrections_project", "corrections", ["brand_id", "project_id", "created_at"], schema=S
    )
    # No foreign key: revisions are the project's memory and must not depend on a task's row.
    op.add_column("revisions", sa.Column("task_id", sa.Uuid(), nullable=True), schema=S)


def downgrade() -> None:
    c = op.get_bind()
    for t in TABLES:
        if c.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {S}.{t})")):
            raise RuntimeError(f"refusing to drop {S}.{t}: it has rows")
    op.drop_column("revisions", "task_id", schema=S)
    for t in TABLES:
        op.drop_table(t, schema=S)
