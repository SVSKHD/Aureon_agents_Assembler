"""OpenAI (Chat Completions): text-only chat (owner decision 2026-12-22).

The ONLY module that talks to api.openai.com (tests/test_ai_gateway.py). No SDK: plain
HTTPS with a Bearer key.

- models: GET /v1/models.
- answer: POST /v1/chat/completions with stream=true and stream_options.include_usage, so the
  last event carries usage: prompt_tokens (prompt_tokens_details.cached_tokens of it read
  from cache) and completion_tokens (reasoning included) as output.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar

from app.ai.pricing import TokenUsage
from app.ai.providers.base import Chunk, HttpTextProvider, ModelInfo
from app.core.config import Settings

API_HOST = "api.openai.com"
BASE = f"https://{API_HOST}/v1"


class OpenAIProvider(HttpTextProvider):
    id: ClassVar[str] = "openai"
    name: ClassVar[str] = "GPT"
    key_setting: ClassVar[str] = "OPENAI_API_KEY"

    @staticmethod
    def _key_of(settings: Settings) -> str:
        return settings.openai_key

    def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self._key}", "content-type": "application/json"}

    def _models_url(self, page_token: str | None) -> str:
        return f"{BASE}/models"

    def _parse_models(self, body: Any) -> tuple[list[ModelInfo], str | None]:
        rows = body.get("data", []) if isinstance(body, dict) else []
        out = [
            ModelInfo(str(m["id"]), str(m["id"]))
            for m in rows
            if isinstance(m, dict) and isinstance(m.get("id"), str)
        ]
        return out, None

    def _request(
        self, model: str, system: str, messages: Sequence[dict[str, Any]], max_tokens: int
    ) -> tuple[str, dict[str, Any]]:
        msgs: list[dict[str, str]] = [{"role": "system", "content": system}] if system else []
        msgs += [{"role": str(m["role"]), "content": str(m["content"])} for m in messages]
        body = {
            "model": model,
            "messages": msgs,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": max_tokens,
        }
        return f"{BASE}/chat/completions", body

    def _chunk(self, data: Any) -> Chunk:
        out = Chunk()
        if not isinstance(data, dict):
            return out
        if data.get("error"):
            raise ValueError("error event")
        if isinstance(data.get("model"), str):
            out.model = data["model"][:64]
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta, dict):
                if isinstance(delta.get("content"), str):
                    out.text += delta["content"]
                if delta.get("refusal"):
                    out.refused = True
            reason = choice.get("finish_reason")
            if reason:
                out.finish = {"stop": "end_turn", "length": "max_tokens"}.get(reason, reason)
                if reason == "content_filter":
                    out.refused, out.finish = True, "refusal"
            break
        usage = data.get("usage")
        if isinstance(usage, dict) and "prompt_tokens" in usage:
            prompt = int(usage.get("prompt_tokens") or 0)
            details = usage.get("prompt_tokens_details") or {}
            cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
            out.usage = TokenUsage(
                input_tokens=max(prompt - cached, 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                cache_read_tokens=cached,
            )
        return out


__all__ = ["API_HOST", "OpenAIProvider"]
