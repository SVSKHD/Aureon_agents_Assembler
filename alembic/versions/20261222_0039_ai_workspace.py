"""AI workspace (docs/48-ai-workspace-api.md): archive and fork columns, Gemini and OpenAI
conversations, artifacts with versions.

- ai.conversations: `archived_at`, `forked_from_conversation_id` (SET NULL when the source is
  deleted) and `forked_from_message_id` (the source row's id, kept as history), and the
  provider check now also allows 'google' and 'openai' (owner decision 2026-12-22, docs/26).
- ai.artifacts and ai.artifact_versions: owner-scoped documents with every version kept
  (at most 100, enforced by the API).
- Grants as in 0038: roles with DML on ai.messages get DML on the new tables (+ sequences),
  SELECT-only roles get SELECT. Idempotent; a no-op where deploy/sql/roles.sql already ran.

Downgrade is refused while any artifact or any Gemini / OpenAI conversation exists (dropping
them would lose the user's work).

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "ai"
PROVIDER_CK = "ck_conversations_provider"
OLD_PROVIDERS = "provider IN ('ollama','openrouter','anthropic','gemini')"
NEW_PROVIDERS = "provider IN ('ollama','openrouter','anthropic','gemini','google','openai')"
KINDS = (
    "kind IN ('code','html','vue','react','markdown','table','mermaid','chart','json','svg',"
    "'document')"
)

GRANTS = """
DO $$
DECLARE
  r record;
  t text;
BEGIN
  FOR r IN
    SELECT rolname FROM pg_roles
    WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(oid, 'ai', 'USAGE')
  LOOP
    FOREACH t IN ARRAY ARRAY['artifacts', 'artifact_versions'] LOOP
      IF has_table_privilege(r.rolname, 'ai.messages', 'INSERT') THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ai.%I TO %I', t, r.rolname);
      ELSIF has_table_privilege(r.rolname, 'ai.messages', 'SELECT') THEN
        EXECUTE format('GRANT SELECT ON ai.%I TO %I', t, r.rolname);
      END IF;
    END LOOP;
    IF has_table_privilege(r.rolname, 'ai.messages', 'INSERT') THEN
      EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ai TO %I', r.rolname);
    END IF;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.add_column(
        "conversations", sa.Column("archived_at", sa.DateTime(timezone=True)), schema=S
    )
    op.add_column(
        "conversations",
        sa.Column(
            "forked_from_conversation_id",
            sa.Uuid(),
            sa.ForeignKey(
                "ai.conversations.id",
                ondelete="SET NULL",
                name=op.f("fk_conversations_forked_from_conversation_id_conversations"),
            ),
        ),
        schema=S,
    )
    op.add_column(
        "conversations", sa.Column("forked_from_message_id", sa.BigInteger()), schema=S
    )
    # The bare name, expanded by the naming convention exactly as 0020 and 0023 did.
    op.drop_constraint(PROVIDER_CK, "conversations", schema=S, type_="check")
    op.create_check_constraint(PROVIDER_CK, "conversations", NEW_PROVIDERS, schema=S)

    op.create_table(
        "artifacts",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid()),
        sa.Column("message_id", sa.BigInteger()),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("language", sa.String(40)),
        sa.Column("current_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(KINDS, name=op.f("ck_artifacts_kind")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["core.users.id"], ondelete="CASCADE",
            name=op.f("fk_artifacts_user_id_users"),
        ),  # fmt: skip
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["ai.conversations.id"], ondelete="SET NULL",
            name=op.f("fk_artifacts_conversation_id_conversations"),
        ),  # fmt: skip
        sa.ForeignKeyConstraint(
            ["message_id"], ["ai.messages.id"], ondelete="SET NULL",
            name=op.f("fk_artifacts_message_id_messages"),
        ),  # fmt: skip
        sa.PrimaryKeyConstraint("id", name=op.f("pk_artifacts")),
        schema=S,
    )
    op.create_index(
        "ix_ai_artifacts_user_id_updated_at", "artifacts", ["user_id", "updated_at"], schema=S
    )
    op.create_index(
        "ix_ai_artifacts_conversation_id", "artifacts", ["conversation_id"], schema=S
    )
    op.create_table(
        "artifact_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(8), nullable=False),
        sa.Column("note", sa.String(500)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("source IN ('ai','user')", name=op.f("ck_artifact_versions_source")),
        sa.ForeignKeyConstraint(
            ["artifact_id"], ["ai.artifacts.id"], ondelete="CASCADE",
            name=op.f("fk_artifact_versions_artifact_id_artifacts"),
        ),  # fmt: skip
        sa.PrimaryKeyConstraint("id", name=op.f("pk_artifact_versions")),
        sa.UniqueConstraint(
            "artifact_id", "version", name=op.f("uq_artifact_versions_artifact_id")
        ),
        schema=S,
    )
    op.execute(GRANTS)


def downgrade() -> None:
    bind = op.get_bind()
    artifacts = bind.scalar(sa.text("SELECT count(*) FROM ai.artifacts"))
    others = bind.scalar(
        sa.text("SELECT count(*) FROM ai.conversations WHERE provider IN ('google','openai')")
    )
    if artifacts or others:
        raise RuntimeError(
            f"refusing to downgrade: {artifacts} artifact(s) and {others} Gemini/OpenAI "
            "conversation(s) exist; export or delete them first"
        )
    op.drop_table("artifact_versions", schema=S)
    op.drop_index("ix_ai_artifacts_conversation_id", table_name="artifacts", schema=S)
    op.drop_index("ix_ai_artifacts_user_id_updated_at", table_name="artifacts", schema=S)
    op.drop_table("artifacts", schema=S)
    op.drop_constraint(PROVIDER_CK, "conversations", schema=S, type_="check")
    op.create_check_constraint(PROVIDER_CK, "conversations", OLD_PROVIDERS, schema=S)
    op.drop_column("conversations", "forked_from_message_id", schema=S)
    op.drop_column("conversations", "forked_from_conversation_id", schema=S)
    op.drop_column("conversations", "archived_at", schema=S)
