"""Observatory Phase 5 responses (docs/platform/PHASE_5_OBSERVATORY.md). Unknown values are
None, never 0."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.plugins import (
    AiCallOut,
    AiTotalsOut,
    ExecutionSummaryOut,
    RunStepOut,
    RunSummaryOut,
)

OpKindLit = Literal["python", "ai", "not_run", "unknown"]


class OperationOut(BaseModel):
    step: RunStepOut
    kind: OpKindLit
    explanation: str
    plugin_ai_usage: str | None  # none | optional | required; None = not recorded
    replaces_ai_purpose: str | None
    executions: list[ExecutionSummaryOut]
    ai_calls: list[AiCallOut]
    ai_totals: AiTotalsOut


class OperationCountsOut(BaseModel):
    python: int
    ai: int
    not_run: int
    unknown: int


class RunOperationsOut(BaseModel):
    run: RunSummaryOut
    python_only: bool
    ai_switched_off: bool  # the workflow's AI switch was off when the run was created
    paused: bool
    counts: OperationCountsOut
    operations: list[OperationOut]


class AttentionOut(BaseModel):
    run: RunSummaryOut
    reason: Literal["awaiting_approval", "paused", "failed"]
    approval_request_id: uuid.UUID | None


class FailureGroupOut(BaseModel):
    workflow_id: str | None
    plugin_id: str
    error_class: str | None
    error_code: str | None
    count: int
    last_at: datetime | None
    sample_run_ids: list[uuid.UUID]


class AiRecommendationOut(BaseModel):
    rule: Literal["plugin_replaces_purpose", "replaceable_calls", "unused_ai_allowance"]
    workflow_id: str | None
    purpose: str | None
    title: str
    detail: str
    ai_calls: int
    cost_known_usd: Decimal
    cost_unknown_calls: int
    plugin: str | None
    runs: int | None


class AiPolicyOut(BaseModel):
    workflow_id: str
    ai_enabled: bool  # the switch; true when no row exists
    latest_version_python_only: bool | None  # None: no compiled version yet
    effective_new_runs: Literal["python_only", "ai_allowed", "unknown"]
    reason: str
    changed_by: uuid.UUID | None
    changed_at: datetime | None


class AiPolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ai_enabled: bool
    reason: str = Field(default="", max_length=200)
