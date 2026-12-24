"""API shapes of /api/v1/builder (Phase 4). They wrap app/builder/contracts.py.

Unknown measurements are null (shown as "unknown"), never 0.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.builder.contracts import (
    AiBlock,
    AiMode,
    CapabilitySpec,
    CompileReport,
    Outcome,
    PluginStage,
    ProposalOrigin,
    ProposalStatus,
    Resolution,
    StaticReport,
)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ----------------------------------------------------------------------------- status


class BuilderSandboxStatusOut(BaseModel):
    available: bool
    reason: str
    required_isolation: str = "runsc"


class BuilderStatusOut(BaseModel):
    enabled: bool
    ai_enabled: bool
    # Why a builder model call would not be made for this user now (null = it would be).
    ai_block: AiBlock | None
    ai_model: str | None
    budget_usd: str | None  # monthly cap, decimal text
    budget_spent_usd: str | None  # null = unknown
    sandbox: BuilderSandboxStatusOut
    generated_execution: Literal["blocked"] = "blocked"
    max_attempts: int


# ----------------------------------------------------------------------------- requirements


class BuilderRequirementIn(_In):
    text: str = Field(min_length=1, max_length=20000)
    params: dict[str, Any] = Field(default_factory=dict, max_length=64)
    ai_mode: AiMode = AiMode.off


class BuilderAiUsageSummaryOut(BaseModel):
    calls: int
    blocked: int
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: str | None
    unknown_cost_calls: int
    by_purpose: dict[str, int] = Field(default_factory=dict)


class BuilderAiCallOut(BaseModel):
    id: int
    at: datetime
    purpose: str
    reason: str
    provider: str | None
    model_requested: str | None
    model_actual: str | None
    attempt: int
    retry_count: int | None
    result: str
    error_code: str | None
    duration_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: str | None
    usage_id: int | None
    workflow_proposal_id: uuid.UUID | None
    plugin_proposal_id: uuid.UUID | None


class BuilderProposalBrief(BaseModel):
    id: uuid.UUID
    revision: int
    origin: ProposalOrigin
    status: ProposalStatus
    published_workflow_id: str | None
    published_version: int | None
    created_at: datetime


class BuilderPluginProposalBrief(BaseModel):
    id: uuid.UUID
    gap_key: str
    revision: int
    plugin_id: str
    stage: PluginStage
    created_at: datetime


class BuilderRequirementSummaryOut(BaseModel):
    id: uuid.UUID
    text: str
    ai_mode: AiMode
    outcome: Outcome
    requirement_key: str
    created_at: datetime


class BuilderRequirementOut(BuilderRequirementSummaryOut):
    params: dict[str, Any]
    correlation_id: uuid.UUID
    resolution: Resolution
    proposals: list[BuilderProposalBrief]
    plugin_proposals: list[BuilderPluginProposalBrief]
    ai_usage: BuilderAiUsageSummaryOut
    created: bool = True  # false on an idempotent replay


# ----------------------------------------------------------------------------- proposals


class BuilderProposalCreateIn(_In):
    mode: Literal["reuse", "compose", "ai"]
    # For mode=reuse: which matched workflow (default: the top match).
    workflow_id: str | None = Field(default=None, max_length=100)
    workflow_version: int | None = Field(default=None, ge=1)
    params: dict[str, Any] = Field(default_factory=dict, max_length=64)


class BuilderProposalRevisionIn(_In):
    # Either a whole v2 definition or a patch (app/builder/composer.py apply_edit).
    definition: dict[str, Any] | None = None
    patch: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=500)


class BuilderGraphNodeOut(BaseModel):
    key: str
    name: str
    plugin: str
    level: int
    depends_on: list[str]
    has_condition: bool
    foreach: bool
    blocked: bool


class BuilderProposalOut(BaseModel):
    id: uuid.UUID
    requirement_id: uuid.UUID
    revision: int
    parent_id: uuid.UUID | None
    origin: ProposalOrigin
    status: ProposalStatus
    definition: dict[str, Any]
    definition_sha256: str
    compile: CompileReport
    nodes: list[BuilderGraphNodeOut]
    edges: list[dict[str, str]]
    reused_workflow_id: str | None
    reused_version: int | None
    approval_request_id: uuid.UUID | None
    approval_status: str | None
    published_workflow_id: str | None
    published_version: int | None
    note: str | None
    ai_calls: list[BuilderAiCallOut]
    created_at: datetime
    created: bool = True


class BuilderSubmitOut(BaseModel):
    proposal_id: uuid.UUID
    status: ProposalStatus
    approval_request_id: uuid.UUID
    approval_status: str
    workflow_id_to_publish: str


# ----------------------------------------------------------------------------- plugin proposals


class BuilderSpecIn(_In):
    # Optional user edits of the deterministic spec (description, criteria, examples).
    overrides: dict[str, Any] = Field(default_factory=dict, max_length=16)


class BuilderPluginProposalOut(BaseModel):
    id: uuid.UUID
    requirement_id: uuid.UUID
    gap_key: str
    revision: int
    stage: PluginStage
    error_code: str | None
    spec: CapabilitySpec
    spec_sha256: str
    files: dict[str, str] | None
    manifest: dict[str, Any] | None
    bundle_sha256: str | None
    bundle_bytes: int | None
    provenance: dict[str, Any] | None
    static_report: StaticReport | None
    static_report_verified: bool | None
    registry_plugin_id: str | None
    registry_version: str | None
    registry_lifecycle: str | None
    sandbox: BuilderSandboxStatusOut
    blocked_reasons: list[str]
    ai_calls: list[BuilderAiCallOut]
    created_at: datetime
    created: bool = True


# ----------------------------------------------------------------------------- discovery & usage


class BuilderCapabilitySearchOut(BaseModel):
    resolution: Resolution


class BuilderUsageOut(BaseModel):
    # One-time agent creation cost (builder model calls) vs recurring execution cost.
    creation: BuilderAiUsageSummaryOut
    execution: BuilderAiUsageSummaryOut
    published_workflows: list[dict[str, Any]]
    runs_counted: int
