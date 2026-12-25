"""Learning Studio (docs/51-learning.md): schema `learning`.

- Tables: evidence (append-only practice and assessment outcomes), cards (Memory Lab with
  spaced-repetition state), preferences, ai_invocations. Every row has `user_id` →
  core.users ON DELETE CASCADE.
- Mastery and dashboard indicators are computed from evidence (app/learning/mastery.py);
  no score column exists that could drift from it.
- ai.usage: ck_usage_budget also accepts 'learning' (the Learning mentor's budget).
- Grants as in 0050 for schema `learning`; deploy/sql/roles.sql lists `learning` too.

Downgrade is refused while any learning row exists (it would delete people's learning
history). With none, it drops the tables and the schema and puts the old budget check back
(NOT VALID while 'learning' usage rows exist).

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "learning"
CK = "ck_usage_budget"
OLD_BUDGETS = "budget IN ('investments','business','chat','reserve','kratos','fitness','places')"
NEW_BUDGETS = (
    "budget IN ('investments','business','chat','reserve','kratos','fitness','places','learning')"
)


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


TABLES = ("evidence", "cards", "ai_invocations", "preferences")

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
    op.execute("CREATE SCHEMA IF NOT EXISTS learning")
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    op.create_check_constraint(op.f(CK), "usage", NEW_BUDGETS, schema="ai")
    op.create_table(
        "ai_invocations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("concept", sa.String(length=160), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=96), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(precision=10, scale=6), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("error", sa.String(length=40), nullable=True),
        sa.Column("mode", sa.String(length=8), nullable=True),
        sa.Column("usage_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in(
                "outcome",
                (
                    "ok",
                    "error",
                    "refused",
                    "budget",
                    "invalid_output",
                ),
            ),
            name=op.f("ck_ai_invocations_outcome"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_ai_invocations_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_invocations")),
        schema="learning",
    )
    op.create_index(
        "ix_learning_ai_invocations_user_id_created_at",
        "ai_invocations",
        ["user_id", "created_at"],
        unique=False,
        schema="learning",
    )
    op.create_table(
        "cards",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("concept", sa.String(length=160), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("front", sa.String(length=4000), nullable=False),
        sa.Column("back", sa.String(length=8000), nullable=False),
        sa.Column("source", sa.String(length=8), server_default="lesson", nullable=False),
        sa.Column("source_ref", sa.String(length=96), nullable=True),
        sa.Column("stage", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("ease", sa.Numeric(precision=3, scale=2), server_default="1.00", nullable=False),
        sa.Column("interval_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("due_on", sa.Date(), nullable=False),
        sa.Column("reps", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lapses", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_review_at", sa.DateTime(timezone=True), nullable=True),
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
            _in(
                "kind",
                (
                    "syntax",
                    "reverse",
                    "completion",
                    "predict",
                    "mistake",
                    "association",
                    "concept",
                ),
            ),
            name=op.f("ck_cards_kind"),
        ),
        sa.CheckConstraint(
            _in(
                "source",
                (
                    "lesson",
                    "note",
                    "mistake",
                    "chat",
                    "manual",
                ),
            ),
            name=op.f("ck_cards_source"),
        ),
        sa.CheckConstraint("ease >= 0.5 AND ease <= 2", name=op.f("ck_cards_ease")),
        sa.CheckConstraint("stage >= 0 AND stage <= 12", name=op.f("ck_cards_stage")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["core.users.id"], name=op.f("fk_cards_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cards")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_cards_user_id_client_id"),
        schema="learning",
    )
    op.create_index(
        "ix_learning_cards_user_id_due_on",
        "cards",
        ["user_id", "due_on"],
        unique=False,
        schema="learning",
    )
    op.create_table(
        "evidence",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("pack", sa.String(length=32), nullable=False),
        sa.Column("pack_version", sa.String(length=16), nullable=False),
        sa.Column("concept", sa.String(length=160), nullable=False),
        sa.Column("item_id", sa.String(length=96), nullable=False),
        sa.Column("activity", sa.String(length=24), nullable=False),
        sa.Column("mode", sa.String(length=8), nullable=False),
        sa.Column("outcome", sa.String(length=8), nullable=False),
        sa.Column("score", sa.Numeric(precision=4, scale=3), nullable=False),
        sa.Column("attempt", sa.SmallInteger(), server_default="1", nullable=False),
        sa.Column("hints_used", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("solution_shown", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("verified_by", sa.String(length=8), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in(
                "activity",
                (
                    "concept_check",
                    "predict_output",
                    "concept_compare",
                    "teach_back",
                    "flashcard",
                    "reverse_card",
                    "fill_missing",
                    "write_from_memory",
                    "code_completion",
                    "learn_by_doing",
                    "build",
                    "speed",
                    "fix_bug",
                    "code_detective",
                    "incident",
                    "challenge",
                    "system_design",
                    "reverse_engineering",
                    "mock_interview",
                ),
            ),
            name=op.f("ck_evidence_activity"),
        ),
        sa.CheckConstraint(
            _in(
                "mode",
                (
                    "mentor",
                    "practice",
                    "exam",
                ),
            ),
            name=op.f("ck_evidence_mode"),
        ),
        sa.CheckConstraint(
            _in(
                "outcome",
                (
                    "pass",
                    "partial",
                    "fail",
                ),
            ),
            name=op.f("ck_evidence_outcome"),
        ),
        sa.CheckConstraint(
            _in(
                "verified_by",
                (
                    "tests",
                    "exact",
                    "ai",
                    "self",
                ),
            ),
            name=op.f("ck_evidence_verified_by"),
        ),
        sa.CheckConstraint("attempt >= 1", name=op.f("ck_evidence_attempt")),
        sa.CheckConstraint("hints_used >= 0", name=op.f("ck_evidence_hints_used")),
        sa.CheckConstraint("score >= 0 AND score <= 1", name=op.f("ck_evidence_score")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_evidence_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_evidence_user_id_client_id"),
        schema="learning",
    )
    op.create_index(
        "ix_learning_evidence_user_id_concept",
        "evidence",
        ["user_id", "concept", "created_at"],
        unique=False,
        schema="learning",
    )
    op.create_index(
        "ix_learning_evidence_user_id_created_at",
        "evidence",
        ["user_id", "created_at"],
        unique=False,
        schema="learning",
    )
    op.create_table(
        "preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "intervals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[1, 3, 7, 14, 30, 60]'::jsonb"),
            nullable=False,
        ),
        sa.Column("ai_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("ai_enabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mentor_language", sa.String(length=2), server_default="en", nullable=False),
        sa.Column(
            "voice",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "revision_suggestions", sa.String(length=4), server_default="ask", nullable=False
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in(
                "mentor_language",
                (
                    "en",
                    "te",
                ),
            ),
            name=op.f("ck_preferences_mentor_language"),
        ),
        sa.CheckConstraint(
            _in(
                "revision_suggestions",
                (
                    "off",
                    "ask",
                ),
            ),
            name=op.f("ck_preferences_revision_suggestions"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_preferences")),
        schema="learning",
    )
    op.execute(GRANTS)


def downgrade() -> None:
    conn = op.get_bind()
    for t in TABLES:
        q = sa.text(f"SELECT EXISTS (SELECT 1 FROM {S}.{t})")  # noqa: S608 (fixed names)
        if conn.execute(q).scalar():
            raise RuntimeError(f"refusing to downgrade: {S}.{t} has rows (learning history)")
    for t in TABLES:
        op.drop_table(t, schema=S)
    op.execute("DROP SCHEMA IF EXISTS learning")
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    used = conn.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM ai.usage WHERE budget = 'learning')")
    ).scalar()
    op.create_check_constraint(
        op.f(CK), "usage", OLD_BUDGETS, schema="ai", postgresql_not_valid=bool(used)
    )
