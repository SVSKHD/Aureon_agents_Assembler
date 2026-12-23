"""Execution trace context and AI-invocation attribution (Phase 2,
docs/platform/EXECUTION_TRACING.md, AI_INVOCATION_ATTRIBUTION.md).

One `TraceContext` is bound (contextvars) around every plugin execution and every workflow
step. Anything that writes durable records inside it — orch events, plugin executions, and
the AI usage store (app/ai/budget.py) — reads it, so an AI call made anywhere below a step is
attributed to that step without threading ids through every signature.

`AiAttribution` says *why* an AI call happens. A workflow-bound call without an attribution is
recorded with purpose `unspecified` (and counted by the attribution tests as a defect).
"""

from __future__ import annotations

import contextlib
import contextvars
import enum
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace


class AiPurpose(enum.StrEnum):
    requirement_interpretation = "requirement_interpretation"
    workflow_generation = "workflow_generation"
    capability_generation = "capability_generation"
    unstructured_interpretation = "unstructured_interpretation"
    research_review = "research_review"
    error_diagnosis = "error_diagnosis"
    human_reasoning = "human_reasoning"  # the user asked a question (chat, voice, assist)
    code_review = "code_review"  # GitHub PR review (Claude CLI)
    other = "other"
    unspecified = "unspecified"


class AiNecessity(enum.StrEnum):
    required = "required"
    optional = "optional"
    user_requested = "user_requested"
    replaceable = "replaceable"  # a deterministic implementation is plausible


class AiCategory(enum.StrEnum):
    workflow = "workflow"  # inside an orch run / plugin execution
    chat = "chat"
    research = "research"
    devops = "devops"
    kratos = "kratos"
    other = "other"


@dataclass(frozen=True, slots=True)
class AiAttribution:
    purpose: AiPurpose = AiPurpose.unspecified
    necessity: AiNecessity = AiNecessity.required
    category: AiCategory = AiCategory.other


@dataclass(frozen=True, slots=True)
class TraceContext:
    correlation_id: uuid.UUID
    workflow_id: str | None = None
    workflow_version: int | None = None
    run_id: uuid.UUID | None = None  # orch.tasks.id
    step_id: uuid.UUID | None = None
    execution_id: uuid.UUID | None = None  # plugins.executions.id
    plugin_id: str | None = None
    plugin_version: str | None = None
    agent_id: str | None = None
    retry_count: int = 0
    parent_event_id: uuid.UUID | None = None
    ai: AiAttribution | None = None


_TRACE: contextvars.ContextVar[TraceContext | None] = contextvars.ContextVar(
    "aureon_trace", default=None
)


def current() -> TraceContext | None:
    return _TRACE.get()


@contextlib.contextmanager
def bind(ctx: TraceContext) -> Iterator[TraceContext]:
    token = _TRACE.set(ctx)
    try:
        yield ctx
    finally:
        _TRACE.reset(token)


@contextlib.contextmanager
def child(**changes: object) -> Iterator[TraceContext]:
    """Bind a copy of the current context with some fields changed (a new correlation id when
    there is no current context)."""
    base = _TRACE.get() or TraceContext(correlation_id=uuid.uuid4())
    with bind(replace(base, **changes)) as ctx:  # type: ignore[arg-type]
        yield ctx


@contextlib.contextmanager
def ai_purpose(
    purpose: AiPurpose,
    necessity: AiNecessity = AiNecessity.required,
    category: AiCategory | None = None,
) -> Iterator[TraceContext]:
    """Declare why the AI calls inside this block happen."""
    base = _TRACE.get()
    cat = category or (AiCategory.workflow if base and base.run_id else AiCategory.other)
    attr = AiAttribution(purpose=purpose, necessity=necessity, category=cat)
    ctx = replace(base, ai=attr) if base else TraceContext(correlation_id=uuid.uuid4(), ai=attr)
    with bind(ctx) as c:
        yield c
