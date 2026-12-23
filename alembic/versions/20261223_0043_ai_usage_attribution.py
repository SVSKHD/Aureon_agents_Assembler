"""AI invocation attribution on ai.usage (Phase 2, docs/platform/AI_INVOCATION_ATTRIBUTION.md).

Adds provider, response_model (the model that answered; `model` stays the requested one, which
pricing keys on), tokens_known / cost_known (false = unknown, never a silent zero), trace links
(correlation, workflow, run, step, execution) and why the call happened (purpose, necessity,
category, retry_count). Existing rows get provider 'anthropic' and purpose 'unspecified'.

Additive with defaults: the previous image's INSERTs keep working.

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S, T = "ai", "usage"
PURPOSES = (
    "'requirement_interpretation','workflow_generation','capability_generation',"
    "'unstructured_interpretation','research_review','error_diagnosis','human_reasoning',"
    "'code_review','other','unspecified'"
)

COLS = (
    ("provider", sa.String(16), "anthropic"),
    ("response_model", sa.String(64), None),
    ("tokens_known", sa.Boolean(), sa.true()),
    ("cost_known", sa.Boolean(), sa.true()),
    ("correlation_id", sa.Uuid(), None),
    ("workflow_id", sa.String(100), None),
    ("workflow_version", sa.Integer(), None),
    ("run_id", sa.Uuid(), None),
    ("step_id", sa.Uuid(), None),
    ("execution_id", sa.Uuid(), None),
    ("purpose", sa.String(40), "unspecified"),
    ("necessity", sa.String(16), "required"),
    ("category", sa.String(16), "other"),
    ("retry_count", sa.SmallInteger(), "0"),
)


def upgrade() -> None:
    for name, typ, default in COLS:
        op.add_column(
            T,
            sa.Column(name, typ, nullable=default is None, server_default=default),
            schema=S,
        )
    op.create_check_constraint("purpose", T, f"purpose IN ({PURPOSES})", schema=S)
    op.create_check_constraint(
        "necessity",
        T,
        "necessity IN ('required','optional','user_requested','replaceable')",
        schema=S,
    )
    op.create_check_constraint(
        "category",
        T,
        "category IN ('workflow','chat','research','devops','kratos','other')",
        schema=S,
    )
    op.create_check_constraint(
        "provider", T, "provider IN ('anthropic','gemini','openai','claude_cli','ollama')", schema=S
    )
    op.create_index("ix_ai_usage_execution", T, ["execution_id"], schema=S)
    op.create_index("ix_ai_usage_run", T, ["run_id"], schema=S)
    op.create_index("ix_ai_usage_correlation", T, ["correlation_id"], schema=S)
    op.create_index("ix_ai_usage_purpose_at", T, ["purpose", "at"], schema=S)


def downgrade() -> None:
    for ix in (
        "ix_ai_usage_purpose_at",
        "ix_ai_usage_correlation",
        "ix_ai_usage_run",
        "ix_ai_usage_execution",
    ):
        op.drop_index(ix, table_name=T, schema=S)
    for ck in ("provider", "category", "necessity", "purpose"):
        op.drop_constraint(ck, T, schema=S, type_="check")
    for name, _typ, _d in reversed(COLS):
        op.drop_column(T, name, schema=S)
