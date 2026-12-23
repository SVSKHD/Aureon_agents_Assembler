"""Response and request models of /api/v1/plugins, /api/v1/workflows, /api/v1/observatory
(Phase 2). Frontend contract: every route returns one of these, never a bare dict.

Never exposed: handler source code, server file paths, secret values (only secret *names*),
raw execution inputs (only the redacted, bounded `input_preview`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.plugins.contract import Lifecycle
from app.plugins.workflows import WorkflowDefinition
from app.workflows.definition import WorkflowDefinitionV2

# Contract enums as Literals, so the OpenAPI schema (and the generated frontend types) carry
# the exact value sets. tests/test_plugins_review_unit.py keeps them equal to the enums /
# CHECK constraints they mirror.
LifecycleLit = Literal[
    "draft",
    "validated",
    "pending_approval",
    "approved",
    "active",
    "disabled",
    "deprecated",
    "revoked",
]
SideEffectLit = Literal["none", "artifact", "internal_write", "external_write", "stop"]
DeterminismLit = Literal["deterministic", "nondeterministic"]
ExecutionModeLit = Literal["inproc", "worker", "sandbox"]
TrustLit = Literal["builtin", "reviewed", "untrusted"]
CreationMethodLit = Literal["builtin", "imported", "ai_generated"]
ExecutionStatusLit = Literal["running", "succeeded", "failed", "timed_out", "refused", "cancelled"]
RunStatusLit = Literal["queued", "running", "awaiting_approval", "succeeded", "failed", "cancelled"]
StepStatusLit = Literal[
    "pending",
    "awaiting_approval",
    "running",
    "succeeded",
    "failed",
    "skipped",
    "cancelled",
    "uncertain",
]

# --- plugins ----------------------------------------------------------------------------------


class PluginOut(BaseModel):
    id: str
    name: str
    description: str
    category: str
    capabilities: list[str]
    tags: list[str]
    author: str
    creation_method: CreationMethodLit
    version_count: int
    latest_active_version: str | None  # display only: execution always pins exactly
    created_at: datetime
    updated_at: datetime


class PluginVersionBrief(BaseModel):
    version: str
    lifecycle: LifecycleLit
    checksum: str
    execution_mode: ExecutionModeLit
    side_effect: SideEffectLit
    determinism: DeterminismLit
    trust: TrustLit
    created_at: datetime


class PluginDetailOut(PluginOut):
    versions: list[PluginVersionBrief]


class ExecutionContractOut(BaseModel):
    determinism: DeterminismLit
    idempotent: bool
    retry_eligible: bool
    side_effect: SideEffectLit
    execution_mode: ExecutionModeLit
    timeout_seconds: int
    limits: dict[str, int]
    ai_usage: str
    replaces_ai_purpose: str | None


class SecurityOut(BaseModel):
    permissions: list[str]
    network: str
    filesystem: str
    secret_refs: list[str]  # setting NAMES, never values
    approval_required: bool
    trust: TrustLit


class DependencyOut(BaseModel):
    distribution: str
    spec: str


class ProvenanceOut(BaseModel):
    creation_method: CreationMethodLit
    author: str
    checksum: str
    wraps: str | None
    source_ref: str | None  # admin only ("module:function"; never a file path)
    test_refs: list[str]


class LifecycleStateOut(BaseModel):
    state: LifecycleLit
    changed_at: datetime
    changed_by: str | None  # admin only (an actor identity); None for other users
    reason: str | None
    executable: bool


class WorkflowRefOut(BaseModel):
    workflow_id: str
    version: int


class PluginVersionDetailOut(BaseModel):
    plugin_id: str
    version: str
    name: str
    description: str
    category: str
    capabilities: list[str]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    config_schema: dict[str, Any]
    contract: ExecutionContractOut
    security: SecurityOut
    provenance: ProvenanceOut
    dependencies: list[DependencyOut]
    lifecycle: LifecycleStateOut
    test_evidence: dict[str, Any]  # test names; absolute filesystem paths are stripped
    compatible_workflow_versions: list[WorkflowRefOut]
    created_at: datetime


class DiscoveryMatchOut(BaseModel):
    plugin_id: str
    version: str
    name: str
    category: str
    capabilities: list[str]
    lifecycle: LifecycleLit
    side_effect: SideEffectLit
    determinism: DeterminismLit
    exact_capability: bool
    score: int
    matched_properties: list[str]
    reuse_runs: int  # the caller's own runs (admins: everyone's); also orders the matches


class PluginUsageOut(BaseModel):
    plugin_id: str
    plugin_version: str
    executions: int
    succeeded: int
    failed: int
    python_only: int
    distinct_runs: int
    distinct_workflows: int
    success_rate: float | None
    p50_ms: float | None
    p95_ms: float | None
    replaces_ai_purpose: str | None


class LifecycleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: Lifecycle
    reason: str = Field(min_length=3, max_length=300)


# --- workflows --------------------------------------------------------------------------------


class WorkflowSummaryOut(BaseModel):
    id: str
    title: str
    description: str
    created_by: str
    created_at: datetime
    version_count: int
    latest_version: int | None


class WorkflowVersionBrief(BaseModel):
    version: int
    sha256: str
    steps: int
    created_by: str
    created_at: datetime


class WorkflowDetailOut(WorkflowSummaryOut):
    versions: list[WorkflowVersionBrief]


class WorkflowVersionOut(BaseModel):
    workflow_id: str
    version: int
    sha256: str
    created_by: str
    created_at: datetime
    created: bool = False  # True only on the request that wrote it
    definition: WorkflowDefinition | WorkflowDefinitionV2
    # Phase 3 (additive): 1 = sequential (Phase 2), 2 = graph with a compiled plan.
    schema_version: int = 1
    plan_sha256: str | None = None


class RunStartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # v1 (schema_version 1): literal input overrides per step key, `{step_key: {name: value}}`
    # (merged over the definition's inputs). v2 (graph): the run inputs the definition
    # declares, `{name: value}`, checked against their declared types.
    inputs: dict[str, Any] = Field(default_factory=dict, max_length=64)


class RunStartOut(BaseModel):
    run_id: uuid.UUID
    title: str
    status: RunStatusLit
    workflow_id: str
    workflow_version: int
    correlation_id: uuid.UUID | None
    created: bool
    created_at: datetime


# --- observatory ------------------------------------------------------------------------------


class RunSummaryOut(BaseModel):
    id: uuid.UUID
    title: str
    status: RunStatusLit
    owner_user_id: uuid.UUID
    workflow_id: str | None
    workflow_version: int | None
    correlation_id: uuid.UUID | None
    steps: int
    executions: int
    ai_calls: int
    created_at: datetime
    finished_at: datetime | None


class RunStepOut(BaseModel):
    id: uuid.UUID
    ordinal: int
    name: str
    agent_id: str
    action: str
    plugin_id: str | None
    plugin_version: str | None
    status: StepStatusLit
    attempt: int
    max_attempts: int
    error_code: str | None
    output: dict[str, Any]  # bounded summary; the full output is on the execution
    started_at: datetime | None
    finished_at: datetime | None


class TraceEventOut(BaseModel):
    id: int
    event_uuid: uuid.UUID
    parent_event_uuid: uuid.UUID | None
    task_id: uuid.UUID
    step_id: uuid.UUID | None
    event: str
    actor: str
    correlation_id: uuid.UUID | None
    execution_id: uuid.UUID | None
    plugin_id: str | None
    plugin_version: str | None
    status: str | None
    duration_ms: int | None
    detail: dict[str, Any]
    created_at: datetime


class ExecutionSummaryOut(BaseModel):
    id: uuid.UUID
    plugin_id: str
    plugin_version: str
    status: ExecutionStatusLit
    correlation_id: uuid.UUID
    run_id: uuid.UUID | None
    step_id: uuid.UUID | None
    workflow_id: str | None
    workflow_version: int | None
    attempt: int
    error_class: str | None
    error_code: str | None
    # At-finish snapshot (analytics recompute AI assistance from ai.usage).
    python_only: bool | None
    ai_calls: int
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    # Phase 3 observability (additive; null = not recorded / not measured, never 0).
    isolation: str | None = None  # inproc | runc_hardened | runsc
    worker_id: str | None = None
    sandbox_id: str | None = None
    fence: int | None = None
    queue_ms: int | None = None
    cpu_ms: int | None = None
    peak_memory_bytes: int | None = None
    resource_source: str | None = None  # rusage | cgroup | unknown
    policy_violation_count: int = 0


class ExecutionDetailOut(ExecutionSummaryOut):
    idempotency_key: str
    input_digest: str
    input_refs: dict[str, Any]
    input_preview: dict[str, Any]  # redacted + bounded; raw inputs are never returned
    config: dict[str, Any]
    output: dict[str, Any] | None
    output_digest: str | None
    output_bytes: int | None
    output_truncated: bool
    artifact_refs: list[str]
    side_effects: list[Any]
    error_message: str | None
    retry_eligible: bool
    resource: dict[str, Any]
    ai_usage_ids: list[int]
    # Phase 3 (additive)
    queued_at: datetime | None = None
    policy_digest: str | None = None
    policy_violations: list[Any] = Field(default_factory=list)
    artifact_sha256: str | None = None


class AiCallOut(BaseModel):
    id: int
    at: datetime
    provider: str
    model: str
    response_model: str | None
    agent: str
    purpose: str
    necessity: str
    category: str
    outcome: str
    # None when tokens_known is false (unknown is never reported as 0).
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    tokens_known: bool
    cost_usd: Decimal | None  # None when the cost is unknown (never folded into 0)
    cost_known: bool
    latency_ms: int
    retry_count: int
    correlation_id: uuid.UUID | None
    workflow_id: str | None
    workflow_version: int | None
    run_id: uuid.UUID | None
    step_id: uuid.UUID | None
    execution_id: uuid.UUID | None


class AiTotalsOut(BaseModel):
    calls: int
    input_tokens: int
    output_tokens: int
    tokens_unknown_calls: int
    cost_known_usd: Decimal
    cost_unknown_calls: int


class RunDetailOut(BaseModel):
    run: RunSummaryOut
    steps: list[RunStepOut]
    events: list[TraceEventOut]
    executions: list[ExecutionSummaryOut]
    ai_calls: list[AiCallOut]
    ai_totals: AiTotalsOut


class TraceOut(BaseModel):
    correlation_id: uuid.UUID
    runs: list[RunSummaryOut]
    events: list[TraceEventOut]
    executions: list[ExecutionSummaryOut]
    ai_calls: list[AiCallOut]
    ai_totals: AiTotalsOut
    # Every event's parent is in this trace (or it is the root): the chain is complete.
    parent_links_complete: bool


class TotalsOut(BaseModel):
    executions: int
    ran: int
    python_only: int
    ai_assisted: int
    failed: int
    by_status: dict[str, int]


class AiBreakdownOut(BaseModel):
    key: str
    calls: int
    input_tokens: int  # known only
    output_tokens: int  # known only
    cache_read_tokens: int  # known only
    cache_write_tokens: int  # known only
    tokens_unknown_calls: int
    cost_known_usd: Decimal
    cost_unknown_calls: int


class EstimateOut(BaseModel):
    value: int
    label: Literal["estimate"] = "estimate"
    method: str


class FailureCountOut(BaseModel):
    error_class: str | None
    error_code: str | None
    count: int


class AiTokenTotalsOut(BaseModel):
    """Summed over calls whose tokens are known; the others are counted, never folded in."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    unknown_token_calls: int


class RuntimeStatsOut(BaseModel):
    """Phase 3 execution accounting in scope (additive to /analytics). Percentiles and sums
    cover measured rows only; the `*_unmeasured` counts say how many finished executions had
    no measurement (never folded into 0)."""

    by_isolation: dict[str, int]  # "unknown" = not recorded
    by_resource_source: dict[str, int]  # "unknown" = not recorded or not measured
    policy_violation_executions: int
    isolation_refused: int
    cancelled: int
    timed_out: int
    queue_p50_ms: float | None
    queue_p95_ms: float | None
    queue_unmeasured: int
    cpu_ms_total: int | None
    cpu_unmeasured: int
    peak_memory_max_bytes: int | None
    peak_memory_unmeasured: int


class AnalyticsOut(BaseModel):
    scope: Literal["own", "all"]
    since: datetime | None
    until: datetime | None
    totals: TotalsOut
    python_only_ratio: float | None
    ai_dependency_ratio: float | None
    plugins: list[PluginUsageOut]
    ai_by_purpose: list[AiBreakdownOut]
    ai_by_category: list[AiBreakdownOut]
    ai_calls: int
    ai_cost_known_usd: Decimal
    ai_cost_unknown_calls: int
    ai_tokens: AiTokenTotalsOut
    estimated_avoided_ai_calls: EstimateOut
    failures: list[FailureCountOut]
    duration_p50_ms: float | None
    duration_p95_ms: float | None
    runtime: RuntimeStatsOut | None = None  # Phase 3 (additive)
