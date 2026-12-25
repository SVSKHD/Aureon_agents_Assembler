"""Test double for the builder AI interface (app/builder/ai_types.py). No model is reached.

    ai = FakeBuilderAi([{"schema_version": 2, ...}, BuilderAiRefused("budget_exhausted")])

Each queued item answers one `call_json`: a dict is validated as the requested model (a
validation failure raises BuilderAiInvalidOutput, as the real one does), an exception is raised.
`block` returns `blocked` (None = allowed). `calls` records every request (prompt included) so
tests can assert minimal context and that no call happened.
"""

from __future__ import annotations

import itertools
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from app.builder.ai_types import AiJson, BuilderAiInvalidOutput, BuilderAiRefused
from app.builder.contracts import AiBlock, AiMode

_ids = itertools.count(1)


class FakeBuilderAi:
    def __init__(self, replies: list[Any] | None = None, *, blocked: AiBlock | None = None) -> None:
        self.replies = list(replies or [])
        self.blocked = blocked
        self.calls: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []

    async def block(self, db: Any, *, user_id: Any, ai_mode: AiMode) -> AiBlock | None:
        if ai_mode == AiMode.off:
            return AiBlock.request_ai_off
        return self.blocked

    async def call_json(self, db: Any, *, model_cls: Any, **kw: Any) -> AiJson:
        self.calls.append({"model_cls": model_cls, **kw})
        blocked = await self.block(db, user_id=kw.get("user_id"), ai_mode=kw["ai_mode"])
        if blocked is not None:
            raise BuilderAiRefused(blocked.value)
        if not self.replies:
            raise AssertionError("FakeBuilderAi: no reply queued for this call")
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        call_id = next(_ids)
        try:
            value = model_cls.model_validate(reply)
        except ValidationError as exc:
            problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
            raise BuilderAiInvalidOutput(problems, call_id=call_id, usage_id=call_id) from None
        return AiJson(
            value=value,
            call_id=call_id,
            usage_id=call_id,
            provider="anthropic",
            model_requested="fake-model",
            model_actual="fake-model",
            input_tokens=100,
            output_tokens=50,
            cost_usd=Decimal("0.001"),
            duration_ms=5,
        )

    async def record_block(self, db: Any, **kw: Any) -> int:
        self.blocks.append(kw)
        return next(_ids)
