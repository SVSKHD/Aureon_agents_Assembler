"""Fitness (docs/49-fitness.md): schema `fitness` with every table of the Fitness module.

- Tables: exercises (custom), favorites, routines, programs, scheduled_workouts, sessions,
  session_sets, active_state, body_metrics, ai_preferences, ai_invocations, tombstones.
  Every row has `user_id` → core.users ON DELETE CASCADE.
- session_sets and active_state reference sessions by (session_id, user_id) → sessions(id,
  user_id): a set can never be attached to another user's workout, even by SQL.
- A partial unique index allows one unfinished (active or paused, not deleted) session per user.
- ai.usage: ck_usage_budget also accepts 'fitness' (the Fitness Agent's budget), the 0035 way.
- Grants as in 0038 for schema `fitness`: every non-superuser role that can use `trading` gets
  USAGE; roles with DML on trading.trading_signals get DML (+ sequences, + default
  privileges), SELECT-only roles get SELECT. Idempotent; deploy/sql/roles.sql lists `fitness`
  too.

Downgrade is refused while any fitness row exists (it would delete people's workout history).
With none, it drops the tables and the schema and puts the old budget check back (NOT VALID
while 'fitness' usage rows exist, so history stays and new ones are refused; the grants go
with the schema).

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "fitness"
CK = "ck_usage_budget"
OLD_BUDGETS = "budget IN ('investments','business','chat','reserve','kratos')"
NEW_BUDGETS = "budget IN ('investments','business','chat','reserve','kratos','fitness')"
TABLES = (
    "active_state", "session_sets", "scheduled_workouts", "sessions", "routines", "programs",
    "exercises", "favorites", "body_metrics", "ai_invocations", "ai_preferences", "tombstones",
)  # fmt: skip

# Children first (scheduled_workouts.session_id is dropped separately, before these).
DROP_ORDER = (
    "active_state", "session_sets", "sessions", "scheduled_workouts", "routines", "programs",
    "exercises", "favorites", "body_metrics", "ai_invocations", "ai_preferences", "tombstones",
)  # fmt: skip
BODY_KINDS = (
    "kind IN ('bodyweight', 'body_fat_pct', 'neck', 'shoulders', 'chest', 'waist', 'hips', "
    "'arm_l', 'arm_r', 'forearm_l', 'forearm_r', 'thigh_l', 'thigh_r', 'calf_l', 'calf_r')"
)
EXERCISE_CATEGORIES = (
    "category IN ('strength', 'mobility', 'stretching', 'cardio', 'bodyweight', "
    "'plyometrics', 'other')"
)
TRACKING = "tracking IN ('weight_reps', 'reps', 'duration', 'distance_duration', 'weight_duration')"

GRANTS = """
DO $$
DECLARE
  r record;
  s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['fitness'] LOOP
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
    op.execute("CREATE SCHEMA IF NOT EXISTS fitness")
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    op.create_check_constraint(op.f(CK), "usage", NEW_BUDGETS, schema="ai")
    op.create_table(
        "ai_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "consent_external_ai", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "workflows",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_ai_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_ai_preferences")),
        schema=S,
    )
    op.create_table(
        "body_metrics",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("value", sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column("unit", sa.String(length=4), nullable=False),
        sa.Column("source", sa.String(length=16), server_default="manual", nullable=False),
        sa.Column("note", sa.String(length=500), server_default="", nullable=False),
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
            BODY_KINDS,
            name=op.f("ck_body_metrics_kind"),
        ),
        sa.CheckConstraint(
            "source IN ('manual', 'healthkit', 'health_connect')",
            name=op.f("ck_body_metrics_source"),
        ),
        sa.CheckConstraint(
            "unit IN ('kg', 'lb', 'cm', 'in', 'pct')", name=op.f("ck_body_metrics_unit")
        ),
        sa.CheckConstraint("value > 0", name=op.f("ck_body_metrics_value")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_body_metrics_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_body_metrics")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_body_metrics_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_body_metrics_user_id_kind_measured_at",
        "body_metrics",
        ["user_id", "kind", "measured_at"],
        unique=False,
        schema=S,
    )
    op.create_index(
        "ix_fitness_body_metrics_user_id_updated_at",
        "body_metrics",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "exercises",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=4000), server_default="", nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("level", sa.String(length=12), server_default="beginner", nullable=False),
        sa.Column("mechanic", sa.String(length=12), nullable=True),
        sa.Column("force", sa.String(length=8), nullable=True),
        sa.Column(
            "equipment",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "primary_muscles",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "secondary_muscles",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "instructions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("based_on", sa.String(length=96), nullable=True),
        sa.Column("tracking", sa.String(length=20), server_default="weight_reps", nullable=False),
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
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            EXERCISE_CATEGORIES,
            name=op.f("ck_exercises_category"),
        ),
        sa.CheckConstraint(
            "force IS NULL OR force IN ('push', 'pull', 'static')", name=op.f("ck_exercises_force")
        ),
        sa.CheckConstraint(
            "level IN ('beginner', 'intermediate', 'expert')", name=op.f("ck_exercises_level")
        ),
        sa.CheckConstraint(
            "mechanic IS NULL OR mechanic IN ('compound', 'isolation')",
            name=op.f("ck_exercises_mechanic"),
        ),
        sa.CheckConstraint(
            TRACKING,
            name=op.f("ck_exercises_tracking"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_exercises_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_exercises")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_exercises_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_exercises_user_id_updated_at",
        "exercises",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "favorites",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("exercise_ref", sa.String(length=96), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_favorites_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "exercise_ref", name=op.f("pk_favorites")),
        schema=S,
    )
    op.create_table(
        "programs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=16), server_default="custom", nullable=False),
        sa.Column("weeks", sa.SmallInteger(), nullable=True),
        sa.Column(
            "schedule",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "rest_policy",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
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
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('ppl', 'upper_lower', 'full_body', 'custom')", name=op.f("ck_programs_kind")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_programs_version")),
        sa.CheckConstraint(
            "weeks IS NULL OR weeks BETWEEN 1 AND 104", name=op.f("ck_programs_weeks")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_programs_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_programs")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_programs_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_programs_user_id_updated_at",
        "programs",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "routines",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("notes", sa.String(length=4000), server_default="", nullable=False),
        sa.Column("kind", sa.String(length=16), server_default="custom", nullable=False),
        sa.Column(
            "items",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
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
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('custom', 'push', 'pull', 'legs', 'upper', 'lower', 'full_body')",
            name=op.f("ck_routines_kind"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_routines_version")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_routines_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routines")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_routines_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_routines_user_id_updated_at",
        "routines",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "tombstones",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("ref", sa.String(length=128), nullable=False),
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_tombstones_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tombstones")),
        schema=S,
    )
    op.create_index(
        "ix_fitness_tombstones_user_id_deleted_at",
        "tombstones",
        ["user_id", "deleted_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "scheduled_workouts",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("scheduled_on", sa.Date(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=True),
        sa.Column("timezone", sa.String(length=64), server_default="UTC", nullable=False),
        sa.Column("routine_id", sa.Uuid(), nullable=True),
        sa.Column("program_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=8), server_default="workout", nullable=False),
        sa.Column("status", sa.String(length=10), server_default="planned", nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=True),
        sa.Column("calendar_doc_id", sa.String(length=256), nullable=True),
        sa.Column("todo_doc_id", sa.String(length=256), nullable=True),
        sa.Column("reminder_doc_id", sa.String(length=256), nullable=True),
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
        sa.CheckConstraint("kind IN ('workout', 'rest')", name=op.f("ck_scheduled_workouts_kind")),
        sa.CheckConstraint(
            "status IN ('planned', 'done', 'skipped')", name=op.f("ck_scheduled_workouts_status")
        ),
        sa.ForeignKeyConstraint(
            ["program_id"],
            ["fitness.programs.id"],
            name=op.f("fk_scheduled_workouts_program_id_programs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["routine_id"],
            ["fitness.routines.id"],
            name=op.f("fk_scheduled_workouts_routine_id_routines"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_scheduled_workouts_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scheduled_workouts")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_scheduled_workouts_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_scheduled_workouts_user_id_scheduled_on",
        "scheduled_workouts",
        ["user_id", "scheduled_on"],
        unique=False,
        schema=S,
    )
    op.create_index(
        "ix_fitness_scheduled_workouts_user_id_updated_at",
        "scheduled_workouts",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "ai_invocations",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("workflow", sa.String(length=32), nullable=False),
        sa.Column("purpose", sa.String(length=200), nullable=False),
        sa.Column("usage_id", sa.BigInteger(), nullable=True),
        sa.Column("provider", sa.String(length=16), server_default="anthropic", nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("input_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=14, scale=6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("latency_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.String(length=64), nullable=True),
        sa.Column(
            "data_categories",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "outcome IN ('ok', 'error', 'refused', 'budget', 'invalid_output')",
            name=op.f("ck_ai_invocations_outcome"),
        ),
        sa.ForeignKeyConstraint(
            ["usage_id"],
            ["ai.usage.id"],
            name=op.f("fk_ai_invocations_usage_id_usage"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_ai_invocations_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_invocations")),
        schema=S,
    )
    op.create_index(
        "ix_fitness_ai_invocations_user_id_created_at",
        "ai_invocations",
        ["user_id", "created_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "sessions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("routine_id", sa.Uuid(), nullable=True),
        sa.Column("scheduled_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="active", nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_seconds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("notes", sa.String(length=4000), server_default="", nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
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
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('active', 'paused', 'completed', 'abandoned')",
            name=op.f("ck_sessions_status"),
        ),
        sa.CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at", name=op.f("ck_sessions_ended_after_start")
        ),
        sa.CheckConstraint("paused_seconds >= 0", name=op.f("ck_sessions_paused_seconds")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_sessions_version")),
        sa.ForeignKeyConstraint(
            ["routine_id"],
            ["fitness.routines.id"],
            name=op.f("fk_sessions_routine_id_routines"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["scheduled_id"],
            ["fitness.scheduled_workouts.id"],
            name=op.f("fk_sessions_scheduled_id_scheduled_workouts"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_sessions_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
        sa.UniqueConstraint("id", "user_id", name="uq_sessions_id_user_id"),
        sa.UniqueConstraint("user_id", "client_id", name="uq_sessions_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_sessions_user_id_started_at",
        "sessions",
        ["user_id", sa.literal_column("started_at DESC")],
        unique=False,
        schema=S,
    )
    op.create_index(
        "ix_fitness_sessions_user_id_updated_at",
        "sessions",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_index(
        "uq_fitness_sessions_one_unfinished",
        "sessions",
        ["user_id"],
        unique=True,
        schema=S,
        postgresql_where=sa.text("status IN ('active', 'paused') AND deleted_at IS NULL"),
    )
    op.create_table(
        "active_state",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column(
            "state",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("device_id", sa.String(length=64), server_default="", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_active_state_version")),
        sa.ForeignKeyConstraint(
            ["session_id", "user_id"],
            ["fitness.sessions.id", "fitness.sessions.user_id"],
            name="fk_active_state_session_id_user_id_sessions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_active_state_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_active_state")),
        schema=S,
    )
    op.create_table(
        "session_sets",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("exercise_ref", sa.String(length=96), nullable=False),
        sa.Column("exercise_name", sa.String(length=120), nullable=False),
        sa.Column(
            "exercise_position", sa.SmallInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("set_index", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("set_type", sa.String(length=10), server_default="normal", nullable=False),
        sa.Column("group_key", sa.String(length=4), nullable=True),
        sa.Column("parent_set_id", sa.BigInteger(), nullable=True),
        sa.Column("reps", sa.SmallInteger(), nullable=True),
        sa.Column("weight_kg", sa.Numeric(precision=7, scale=2), nullable=True),
        sa.Column("duration_s", sa.Integer(), nullable=True),
        sa.Column("distance_m", sa.Numeric(precision=9, scale=2), nullable=True),
        sa.Column("rpe", sa.Numeric(precision=3, scale=1), nullable=True),
        sa.Column("rest_s", sa.Integer(), nullable=True),
        sa.Column("completed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("substituted_from", sa.String(length=96), nullable=True),
        sa.Column("notes", sa.String(length=1000), server_default="", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "set_type IN ('normal', 'warmup', 'drop', 'failure')",
            name=op.f("ck_session_sets_set_type"),
        ),
        sa.CheckConstraint(
            "distance_m IS NULL OR distance_m BETWEEN 0 AND 1000000",
            name=op.f("ck_session_sets_distance_m"),
        ),
        sa.CheckConstraint(
            "duration_s IS NULL OR duration_s BETWEEN 0 AND 86400",
            name=op.f("ck_session_sets_duration_s"),
        ),
        sa.CheckConstraint(
            "reps IS NULL OR reps BETWEEN 0 AND 1000", name=op.f("ck_session_sets_reps")
        ),
        sa.CheckConstraint(
            "rest_s IS NULL OR rest_s BETWEEN 0 AND 86400", name=op.f("ck_session_sets_rest_s")
        ),
        sa.CheckConstraint("rpe IS NULL OR rpe BETWEEN 1 AND 10", name=op.f("ck_session_sets_rpe")),
        sa.CheckConstraint(
            "weight_kg IS NULL OR weight_kg BETWEEN 0 AND 1500",
            name=op.f("ck_session_sets_weight_kg"),
        ),
        sa.ForeignKeyConstraint(
            ["parent_set_id"],
            ["fitness.session_sets.id"],
            name=op.f("fk_session_sets_parent_set_id_session_sets"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "user_id"],
            ["fitness.sessions.id", "fitness.sessions.user_id"],
            name="fk_session_sets_session_id_user_id_sessions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_session_sets_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_session_sets")),
        sa.UniqueConstraint("session_id", "client_id", name="uq_session_sets_session_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_fitness_session_sets_user_id_exercise_ref_completed_at",
        "session_sets",
        ["user_id", "exercise_ref", "completed_at"],
        unique=False,
        schema=S,
    )
    op.create_index(
        "ix_fitness_session_sets_user_id_updated_at",
        "session_sets",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )

    # scheduled_workouts and sessions point at each other: this one is added last.
    op.create_foreign_key(
        op.f("fk_scheduled_workouts_session_id_sessions"),
        "scheduled_workouts",
        "sessions",
        ["session_id"],
        ["id"],
        source_schema=S,
        referent_schema=S,
        ondelete="SET NULL",
    )
    op.execute(GRANTS)


def downgrade() -> None:
    bind = op.get_bind()
    counts = {
        t: bind.scalar(sa.text(f"SELECT count(*) FROM fitness.{t}"))  # noqa: S608 (fixed names)
        for t in TABLES
    }
    held = {t: n for t, n in counts.items() if n}
    if held:
        listed = ", ".join(f"{n} in {t}" for t, n in held.items())
        raise RuntimeError(
            f"refusing to downgrade: fitness data exists ({listed}); export it "
            "(GET /api/v1/fitness/export) or delete it (DELETE /api/v1/fitness/data) first"
        )
    op.drop_constraint(
        op.f("fk_scheduled_workouts_session_id_sessions"),
        "scheduled_workouts",
        schema=S,
        type_="foreignkey",
    )
    for t in DROP_ORDER:
        op.drop_table(t, schema=S)
    op.execute("DROP SCHEMA IF EXISTS fitness")
    fitness_usage = bind.scalar(sa.text("SELECT count(*) FROM ai.usage WHERE budget = 'fitness'"))
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    op.execute(f"ALTER TABLE ai.usage ADD CONSTRAINT {CK} CHECK ({OLD_BUDGETS}) NOT VALID")
    if not fitness_usage:
        op.execute(f"ALTER TABLE ai.usage VALIDATE CONSTRAINT {CK}")
