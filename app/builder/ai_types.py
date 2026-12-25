"""The builder's AI interface (Workstream F implements it in app/builder/ai.py).

Workstreams B (designer) and C (generator) depend only on this protocol, so they are tested
with `tests/builder_fakes.py` FakeBuilderAi and never reach a model in tests.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

from app.builder.contracts import AiBlock, AiMode

BuilderPurpose = Literal[
    "requirement_interpretation", "workflow_generation", "capability_generation"
]
M = TypeVar("M", bound=BaseModel)


class BuilderAiRefused(Exception):
    """No model call was made, or the gateway refused it. `code` is an AiBlock value
    (request_ai_off, builder_ai_disabled, ai_paused, ai_not_configured, budget_exhausted,
    daily_limit) or a gateway code (budget_exceeded, model_not_priced, refused, rate_limited,
    timeout, ai_auth_failed, ai_error)."""

    def __init__(self, code: str, message: str = "", *, call_id: int | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.call_id = call_id


class BuilderAiInvalidOutput(Exception):
    """The model answered, but not with a valid object of the requested shape. The call was
    made and recorded (tokens spent); the caller may retry with `problems` as feedback."""

    def __init__(
        self,
        problems: list[str],
        *,
        call_id: int | None,
        usage_id: int | None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        super().__init__("; ".join(problems)[:500] or "invalid model output")
        self.problems = problems
        self.call_id = call_id
        self.usage_id = usage_id
        # The tokens the failed attempt spent (None = unknown), so totals stay complete.
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd


@dataclass(frozen=True)
class AiJson:
    value: Any  # an instance of the requested pydantic model
    call_id: int  # builder.ai_calls.id
    usage_id: int | None  # ai.usage.id (None only if the gateway recorded none)
    provider: str
    model_requested: str
    model_actual: str | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None  # None = unknown
    duration_ms: int
    extra: dict[str, Any] = field(default_factory=dict)


class BuilderAiLike(Protocol):
    async def block(self, db: Any, *, user_id: uuid.UUID, ai_mode: AiMode) -> AiBlock | None:
        """Why a model call would not be made now (None = it would be). Cheap; no prompt."""
        ...

    async def call_json(
        self,
        db: Any,
        *,
        user_id: uuid.UUID,
        ai_mode: AiMode,
        purpose: BuilderPurpose,
        reason: str,
        model_cls: type[M],
        system: str,
        prompt: str,
        requirement_id: uuid.UUID | None,
        workflow_proposal_id: uuid.UUID | None = None,
        plugin_proposal_id: uuid.UUID | None = None,
        correlation_id: uuid.UUID | None = None,
        attempt: int = 1,
        max_tokens: int | None = None,
    ) -> AiJson:
        """One model call returning one JSON object validated as `model_cls`.

        Raises BuilderAiRefused (nothing sent, or refused by the gateway) or
        BuilderAiInvalidOutput (sent and recorded, output unusable). Every attempt and every
        refusal writes a builder.ai_calls row in the caller's transaction (`db`)."""
        ...

    async def record_block(
        self,
        db: Any,
        *,
        user_id: uuid.UUID,
        purpose: BuilderPurpose,
        reason: str,
        block: AiBlock,
        requirement_id: uuid.UUID | None,
        workflow_proposal_id: uuid.UUID | None = None,
        plugin_proposal_id: uuid.UUID | None = None,
        correlation_id: uuid.UUID | None = None,
    ) -> int:
        """Record a model call that was needed but not made (`result=blocked`, no tokens) when
        a caller checked `block()` itself before building a prompt. Returns the row id."""
        ...
