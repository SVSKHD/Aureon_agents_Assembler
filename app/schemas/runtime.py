"""Request and response models of /api/v1/runtime (Phase 3, PHASE_3_CONTRACTS.md section 8).

The field names here ARE the contract the Astra runtime workspace types
(`astra-phase3/src/services/runtime.types.ts`) are written against;
tests/test_runtime_api_unit.py keeps them equal to section 8.

Rule: a number that was not measured is `None` (JSON null), never 0 and never an estimate.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.plugins import RunStatusLit, StepStatusLit, TraceEventOut

EngineLit = Literal["sequential", "graph"]
TriggerRuleLit = Literal["all_success", "none_failed", "all_done"]
ReconcileDecisionLit = Literal["done", "not_done"]


class RuntimeRunSummary(BaseModel):
    id: uuid.UUID
    workflow_id: str | None
    workflow_version: int | None
    title: str
    status: RunStatusLit
    paused: bool
    cancel_requested: bool
    engine: EngineLit
    # The run's enforced python-only flag (graph runs); None for sequential runs, which have
    # no such enforcement (not recorded).
    python_only: bool | None
    created_at: datetime
    finished_at: datetime | None
    step_counts: dict[str, int]  # {step status: count}, over every step row of the run
    # ai.usage rows attributed to the run or to one of its executions.
    ai_calls: int
    # input + output tokens of those calls; None when any of them has unknown tokens.
    ai_tokens: int | None


class RuntimeEdge(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from", serialization_alias="from")
    to: str


class RuntimeStep(BaseModel):
    # identity
    id: uuid.UUID
    key: str
    name: str
    status: StepStatusLit
    skip_reason: str | None
    parent_key: str | None
    iteration_index: int | None
    # graph
    depends_on: list[str]
    trigger_rule: TriggerRuleLit | None
    condition: Any | None  # the condition AST, display only
    # plugin
    plugin_id: str | None
    plugin_version: str | None
    # execution (from the step's current plugins.executions row; None when it has none)
    isolation: str | None
    python_only: bool | None
    attempt: int | None
    max_attempts: int | None
    error_code: str | None
    execution_id: uuid.UUID | None
    approval_request_id: uuid.UUID | None
    artifact_refs: list[str] | None
    # timing
    ready_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    # resources
    queue_ms: int | None  # started_at - ready_at, when both were recorded
    duration_ms: int | None
    cpu_ms: int | None
    peak_memory_bytes: int | None
    resource_source: str | None
    checkpoint_seq: int | None
    # Phase 3 observability additions (optional in the contract): who ran the attempt and
    # under which lease and policy.
    fence: int | None = None
    worker_id: str | None = None
    sandbox_id: str | None = None
    policy_violations: list[Any] | None = None
    error_class: str | None = None
    execution_status: str | None = None


class RuntimeRunDetail(RuntimeRunSummary):
    budget: dict[str, Any] | None
    budget_used: dict[str, Any] | None
    steps: list[RuntimeStep]
    edges: list[RuntimeEdge]
    correlation_id: uuid.UUID | None
    # Optional addition: the side-effect ledger rows of the run (ids and statuses only).
    side_effects: list[RuntimeSideEffect] = Field(default_factory=list)


class RuntimeSideEffect(BaseModel):
    id: int
    step_id: uuid.UUID | None
    execution_id: uuid.UUID | None
    kind: str
    status: str
    plugin_id: str | None
    plugin_version: str | None
    fence: int | None
    created_at: datetime
    updated_at: datetime


class RuntimeEventsPage(BaseModel):
    items: list[TraceEventOut]
    # The highest event id returned, or the cursor that was sent when nothing is new
    # (None only when no cursor was sent and the run has no event yet).
    last_id: int | None


class RuntimeGraphNode(BaseModel):
    model_config = ConfigDict(extra="allow")

    key: str


class RuntimeGraph(BaseModel):
    workflow_id: str
    version: int
    schema_version: int
    nodes: list[RuntimeGraphNode]
    edges: list[RuntimeEdge]
    levels: list[list[str]]
    plan_sha256: str | None


class RuntimeControlIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=200)


class RuntimeRetryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_keys: list[str] | None = Field(default=None, max_length=256)
    # F-1: the retried run's pause state is set here, never inherited. False (default): it
    # runs at once, even if it was paused before it failed or was cancelled. True: it is
    # re-queued paused and waits for Resume.
    paused: bool = False


class RuntimeReconcileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ReconcileDecisionLit
    note: str | None = Field(default=None, max_length=500)


RuntimeRunDetail.model_rebuild()

__all__ = [
    "RuntimeControlIn",
    "RuntimeEdge",
    "RuntimeEventsPage",
    "RuntimeGraph",
    "RuntimeGraphNode",
    "RuntimeReconcileIn",
    "RuntimeRetryIn",
    "RuntimeRunDetail",
    "RuntimeRunSummary",
    "RuntimeSideEffect",
    "RuntimeStep",
]
