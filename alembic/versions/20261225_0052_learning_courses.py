"""Learning courses (docs/51-learning.md): generated courses, their lessons, the generation
jobs and learning paths, in schema `learning`.

- courses: one person's course; `plan` is the approved syllabus with stable concept ids,
  `pending_plan` a revision waiting for approval.
- course_lessons: planned → generated → validated (or failed); studied only when published.
- course_jobs: each course-building run with its steps.
- paths: courses combined into a learning path.
Every row has `user_id` → core.users ON DELETE CASCADE. Grants follow 0051 (schema default
privileges already cover new tables).

Downgrade is refused while any course exists.

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "learning"
TABLES = ("paths", "course_jobs", "course_lessons", "courses")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


GRANTS = """
DO $$
DECLARE
  r record;
  s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['learning'] LOOP
    CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
    FOR r IN
      SELECT rolname FROM pg_roles
      WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
        AND has_schema_privilege(oid, 'trading', 'USAGE')
    LOOP
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, r.rolname);
      IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
                       s, r.rolname);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT USAGE, SELECT ON SEQUENCES TO %I', s, r.rolname);
      ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO %I',
                       s, r.rolname);
      END IF;
    END LOOP;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.create_table(
        "courses",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("technology", sa.String(length=32), nullable=False),
        sa.Column("technology_name", sa.String(length=80), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("level", sa.String(length=12), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("objective", sa.String(length=1200), nullable=False),
        sa.Column("language", sa.String(length=32), server_default="none", nullable=False),
        sa.Column("run", sa.String(length=12), server_default="none", nullable=False),
        sa.Column("status", sa.String(length=12), server_default="draft", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("request", sa.String(length=2000), server_default="", nullable=False),
        sa.Column(
            "plan",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("pending_plan", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "review",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("last_concept", sa.String(length=160), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in(
                "level",
                (
                    "beginner",
                    "intermediate",
                    "advanced",
                    "expert",
                ),
            ),
            name=op.f("ck_courses_level"),
        ),
        sa.CheckConstraint(
            _in(
                "run",
                (
                    "javascript",
                    "none",
                ),
            ),
            name=op.f("ck_courses_run"),
        ),
        sa.CheckConstraint(
            _in(
                "status",
                (
                    "draft",
                    "building",
                    "published",
                    "archived",
                ),
            ),
            name=op.f("ck_courses_status"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_courses_version")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_courses_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_courses")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_courses_user_id_client_id"),
        schema="learning",
    )
    op.create_index(
        "ix_learning_courses_user_id_updated_at",
        "courses",
        ["user_id", "updated_at"],
        unique=False,
        schema="learning",
    )
    op.create_table(
        "paths",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column(
            "course_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["core.users.id"], name=op.f("fk_paths_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paths")),
        schema="learning",
    )
    op.create_index(
        "ix_learning_paths_user_id", "paths", ["user_id"], unique=False, schema="learning"
    )
    op.create_table(
        "course_jobs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("course_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="running", nullable=False),
        sa.Column("request", sa.String(length=2000), server_default="", nullable=False),
        sa.Column(
            "steps",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("error", sa.String(length=400), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in(
                "kind",
                (
                    "plan",
                    "revise",
                    "lessons",
                    "more",
                ),
            ),
            name=op.f("ck_course_jobs_kind"),
        ),
        sa.CheckConstraint(
            _in(
                "status",
                (
                    "running",
                    "needs_approval",
                    "done",
                    "failed",
                ),
            ),
            name=op.f("ck_course_jobs_status"),
        ),
        sa.ForeignKeyConstraint(
            ["course_id"],
            ["learning.courses.id"],
            name=op.f("fk_course_jobs_course_id_courses"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_course_jobs_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_course_jobs")),
        schema="learning",
    )
    op.create_index(
        "ix_learning_course_jobs_user_id_created_at",
        "course_jobs",
        ["user_id", "created_at"],
        unique=False,
        schema="learning",
    )
    op.create_table(
        "course_lessons",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("course_id", sa.Uuid(), nullable=False),
        sa.Column("concept_id", sa.String(length=160), nullable=False),
        sa.Column("module_key", sa.String(length=48), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("summary", sa.String(length=400), server_default="", nullable=False),
        sa.Column("status", sa.String(length=12), server_default="planned", nullable=False),
        sa.Column("published", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "checks",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "extras",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("error", sa.String(length=400), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in(
                "status",
                (
                    "planned",
                    "generating",
                    "generated",
                    "validated",
                    "failed",
                    "removed",
                ),
            ),
            name=op.f("ck_course_lessons_status"),
        ),
        sa.ForeignKeyConstraint(
            ["course_id"],
            ["learning.courses.id"],
            name=op.f("fk_course_lessons_course_id_courses"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_course_lessons_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_course_lessons")),
        sa.UniqueConstraint(
            "course_id", "concept_id", name="uq_course_lessons_course_id_concept_id"
        ),
        schema="learning",
    )
    op.create_index(
        "ix_learning_course_lessons_course_id_position",
        "course_lessons",
        ["course_id", "position"],
        unique=False,
        schema="learning",
    )
    op.execute(GRANTS)


def downgrade() -> None:
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT EXISTS (SELECT 1 FROM learning.courses)")).scalar():
        raise RuntimeError("refusing to downgrade: learning.courses has rows")
    for t in TABLES:
        op.drop_table(t, schema=S)
