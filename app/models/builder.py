"""Dynamic Agent Builder (Phase 4), schema `builder` (migration 0052).

Every row except `requirement_mappings` belongs to one user (`owner_user_id` → core.users ON
DELETE CASCADE). The API scopes every query by it and answers 404 for another account's row;
admins read all rows but act on them only through the approval engine.

- requirements            submitted requirements and their deterministic resolution
- workflow_proposals      workflow definitions (revisions are new rows; content immutable)
- plugin_proposals        capability specs and generated packages (content immutable once set)
- ai_calls                every builder model call or refusal, linked to ai.usage when one
                          was recorded (append-only)
- ai_reservations         the daily builder AI limit: one row per call a user may send, taken
                          before the call and committed on its own (migration 0056)
- requirement_mappings    requirement key → published workflow version (reuse; global, like
                          orch.workflows)

Generated source lives in `plugin_proposals.files` / `bundle` as data. Nothing reads it as
code: the API process and the workers never import or execute it.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "builder"
USERS = "core.users.id"

AI_MODES = ("off", "allowed")
OUTCOMES = (
    "reuse_workflow", "needs_parameters", "compose", "ambiguous", "needs_ai_design",
    "capability_gap",
)  # fmt: skip
ORIGINS = ("reuse", "compose", "ai", "edit")
PROPOSAL_STATUSES = (
    "invalid", "valid", "blocked", "submitted", "published", "rejected", "invalidated",
    "superseded",
)  # fmt: skip
PLUGIN_STAGES = (
    "spec_ready", "generation_failed", "generated", "static_failed", "static_passed",
    "draft_registered", "sandbox_validation_pending", "sandbox_validation_passed",
    "approval_pending", "approved", "active", "rejected", "superseded", "disabled",
    "deprecated", "revoked",
)  # fmt: skip
AI_PURPOSES = ("requirement_interpretation", "workflow_generation", "capability_generation")
AI_RESULTS = ("ok", "invalid_output", "refused", "blocked", "error")
# reserved (outcome unknown; counts) -> sent (counts) | released (never sent; does not count)
RESERVATION_STATES = ("reserved", "sent", "released")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


class BuilderRequirement(Base):
    __tablename__ = "requirements"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "idempotency_key", name="uq_requirements_owner_idem"),
        CheckConstraint(_in("ai_mode", AI_MODES), name="ai_mode"),
        CheckConstraint(_in("outcome", OUTCOMES), name="outcome"),
        CheckConstraint("char_length(text) BETWEEN 1 AND 20000", name="text_length"),
        CheckConstraint("char_length(requirement_key) = 64", name="requirement_key_length"),
        CheckConstraint("char_length(request_digest) = 64", name="request_digest_length"),
        Index("ix_builder_requirements_owner_created", "owner_user_id", "created_at"),
        Index("ix_builder_requirements_key", "requirement_key"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(USERS, ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default="{}")
    ai_mode: Mapped[str] = mapped_column(String(8), nullable=False)
    requirement_key: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    resolution: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class BuilderWorkflowProposal(Base):
    __tablename__ = "workflow_proposals"
    __table_args__ = (
        UniqueConstraint("requirement_id", "revision", name="uq_workflow_proposals_revision"),
        CheckConstraint(_in("origin", ORIGINS), name="origin"),
        CheckConstraint(_in("status", PROPOSAL_STATUSES), name="status"),
        CheckConstraint("revision >= 1", name="revision"),
        CheckConstraint("char_length(definition_sha256) = 64", name="definition_sha256_length"),
        Index("ix_builder_workflow_proposals_owner", "owner_user_id", "created_at"),
        Index("ix_builder_workflow_proposals_context", "owner_user_id", "context_sha256"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    requirement_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(f"{S}.requirements.id", ondelete="CASCADE"), nullable=False
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(USERS, ondelete="CASCADE"), nullable=False
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey(f"{S}.workflow_proposals.id", ondelete="SET NULL")
    )
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    # A v2 definition (app.workflows.definition.WorkflowDefinitionV2), or for origin=reuse
    # the reused version's definition. Immutable (trigger).
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    definition_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    compile: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # CompileReport
    # Hash of the AI prompt context (candidates + requirement) for duplicate prevention.
    context_sha256: Mapped[str | None] = mapped_column(String(64))
    reused_workflow_id: Mapped[str | None] = mapped_column(String(100))
    reused_version: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    published_workflow_id: Mapped[str | None] = mapped_column(String(100))
    published_version: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class BuilderPluginProposal(Base):
    __tablename__ = "plugin_proposals"
    __table_args__ = (
        UniqueConstraint(
            "requirement_id", "gap_key", "revision", name="uq_plugin_proposals_revision"
        ),
        CheckConstraint(_in("stage", PLUGIN_STAGES), name="stage"),
        CheckConstraint("revision >= 1", name="revision"),
        CheckConstraint("char_length(spec_sha256) = 64", name="spec_sha256_length"),
        CheckConstraint(
            "bundle_sha256 IS NULL OR char_length(bundle_sha256) = 64", name="bundle_sha256_length"
        ),
        CheckConstraint(
            "(bundle IS NULL) = (bundle_sha256 IS NULL)", name="bundle_and_sha256_together"
        ),
        CheckConstraint(
            "bundle IS NULL OR octet_length(bundle) BETWEEN 1 AND 2097152", name="bundle_size"
        ),
        Index("ix_builder_plugin_proposals_owner", "owner_user_id", "created_at"),
        Index("ix_builder_plugin_proposals_spec", "owner_user_id", "spec_sha256"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    requirement_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(f"{S}.requirements.id", ondelete="CASCADE"), nullable=False
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(USERS, ondelete="CASCADE"), nullable=False
    )
    gap_key: Mapped[str] = mapped_column(String(40), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey(f"{S}.plugin_proposals.id", ondelete="SET NULL")
    )
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # CapabilitySpec
    spec_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # Set once by generation (trigger: NULL -> value only).
    files: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    manifest: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    bundle: Mapped[bytes | None] = mapped_column(LargeBinary)
    bundle_sha256: Mapped[str | None] = mapped_column(String(64))
    provenance: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    static_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # StaticReport
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    # The registry draft once imported (plugins.plugin_versions).
    registry_plugin_id: Mapped[str | None] = mapped_column(String(100))
    registry_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class BuilderAiCall(Base):
    __tablename__ = "ai_calls"
    __table_args__ = (
        CheckConstraint(_in("purpose", AI_PURPOSES), name="purpose"),
        CheckConstraint(_in("result", AI_RESULTS), name="result"),
        CheckConstraint("attempt >= 0", name="attempt"),
        Index("ix_builder_ai_calls_requirement", "requirement_id"),
        Index("ix_builder_ai_calls_owner_at", "owner_user_id", "at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(USERS, ondelete="CASCADE"), nullable=False
    )
    requirement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey(f"{S}.requirements.id", ondelete="CASCADE")
    )
    workflow_proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey(f"{S}.workflow_proposals.id", ondelete="SET NULL")
    )
    plugin_proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey(f"{S}.plugin_proposals.id", ondelete="SET NULL")
    )
    purpose: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(20))
    model_requested: Mapped[str | None] = mapped_column(String(100))
    model_actual: Mapped[str | None] = mapped_column(String(100))
    usage_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("ai.usage.id", ondelete="SET NULL")
    )
    attempt: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    retry_count: Mapped[int | None] = mapped_column(SmallInteger)  # None = unknown (SDK)
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    cost_known: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class BuilderAiReservation(Base):
    """One builder model call a user is allowed to send today (migration 0056). Written and
    settled in its own committed transaction (`app.builder.ai.BuilderAi.reserve`), never in
    the caller's: a reservation outlives a builder operation that rolls back."""

    __tablename__ = "ai_reservations"
    __table_args__ = (
        CheckConstraint(_in("state", RESERVATION_STATES), name="state"),
        CheckConstraint(_in("purpose", AI_PURPOSES), name="purpose"),
        Index("ix_builder_ai_reservations_owner_day", "owner_user_id", "day"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey(USERS, ondelete="CASCADE"), nullable=False
    )
    day: Mapped[date] = mapped_column(Date, nullable=False)  # Asia/Kolkata calendar day
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    purpose: Mapped[str] = mapped_column(String(40), nullable=False)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(String(10), nullable=False, server_default="reserved")
    usage_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("ai.usage.id", ondelete="SET NULL")
    )
    call_id: Mapped[int | None] = mapped_column(BigInteger)  # no FK: ai_calls may roll back
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BuilderRequirementMapping(Base):
    __tablename__ = "requirement_mappings"
    __table_args__ = (
        UniqueConstraint(
            "requirement_key", "workflow_id", "workflow_version", name="uq_requirement_mappings"
        ),
        Index("ix_builder_requirement_mappings_key", "requirement_key"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    requirement_key: Mapped[str] = mapped_column(String(64), nullable=False)
    workflow_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("orch.workflows.id", ondelete="RESTRICT"), nullable=False
    )
    workflow_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey(f"{S}.workflow_proposals.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class BuilderWriteRequest(Base):
    """The Idempotency-Key of a builder write: a replay with the same body returns the stored
    result; another body under the same key is refused (409)."""

    __tablename__ = "write_requests"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "idempotency_key", name="uq_write_requests_owner_key"),
        CheckConstraint("char_length(request_digest) = 64", name="request_digest_length"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("core.users.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    result_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    result_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
