"""Gemini (Google Generative Language API): text-only chat (owner decision 2026-12-22).

The ONLY module that talks to generativelanguage.googleapis.com (tests/test_ai_gateway.py).
No SDK: plain HTTPS with the key in the `x-goog-api-key` header (never in the URL).

- models: GET /v1beta/models (paged); only models that support generateContent.
- answer: POST /v1beta/models/{model}:streamGenerateContent?alt=sse, server-sent events.
  Usage: promptTokenCount (cachedContentTokenCount of it read from cache),
  candidatesTokenCount + thoughtsTokenCount as output. Thought parts are never shown.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar
from urllib.parse import quote

from app.ai.pricing import TokenUsage
from app.ai.providers.base import Chunk, HttpTextProvider, ModelInfo
from app.core.config import Settings

API_HOST = "generativelanguage.googleapis.com"
BASE = f"https://{API_HOST}/v1beta"
BLOCKED = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"})


class GeminiProvider(HttpTextProvider):
    id: ClassVar[str] = "google"
    name: ClassVar[str] = "Gemini"
    key_setting: ClassVar[str] = "GEMINI_API_KEY"

    @staticmethod
    def _key_of(settings: Settings) -> str:
        return settings.gemini_key

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._key, "content-type": "application/json"}

    def _models_url(self, page_token: str | None) -> str:
        url = f"{BASE}/models?pageSize=1000"
        return f"{url}&pageToken={quote(page_token, safe='')}" if page_token else url

    def _parse_models(self, body: Any) -> tuple[list[ModelInfo], str | None]:
        out: list[ModelInfo] = []
        for m in body.get("models", []) if isinstance(body, dict) else []:
            if not isinstance(m, dict):
                continue
            methods = m.get("supportedGenerationMethods") or []
            name = str(m.get("name", ""))
            if "generateContent" not in methods or not name.startswith("models/"):
                continue
            mid = name.removeprefix("models/")
            out.append(ModelInfo(mid, str(m.get("displayName") or mid)[:120]))
        token = body.get("nextPageToken") if isinstance(body, dict) else None
        return out, str(token) if token else None

    def _request(
        self, model: str, system: str, messages: Sequence[dict[str, Any]], max_tokens: int
    ) -> tuple[str, dict[str, Any]]:
        contents = [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": str(m["content"])}],
            }
            for m in messages
        ]
        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        url = f"{BASE}/models/{quote(model, safe='.-_')}:streamGenerateContent?alt=sse"
        return url, body

    def _chunk(self, data: Any) -> Chunk:
        out = Chunk()
        if not isinstance(data, dict):
            return out
        if data.get("error"):
            raise ValueError("error event")
        if isinstance(data.get("modelVersion"), str):
            out.model = data["modelVersion"][:64]
        feedback = data.get("promptFeedback") or {}
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            out.refused, out.finish = True, "refusal"
        for cand in data.get("candidates") or []:
            if not isinstance(cand, dict):
                continue
            parts = (cand.get("content") or {}).get("parts") or []
            out.text += "".join(
                str(p.get("text", ""))
                for p in parts
                if isinstance(p, dict) and not p.get("thought")
            )
            reason = cand.get("finishReason")
            if reason:
                out.finish = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens"}.get(
                    str(reason), str(reason).lower()
                )
                if reason in BLOCKED:
                    out.refused, out.finish = True, "refusal"
            break  # one candidate is asked for
        meta = data.get("usageMetadata")
        if isinstance(meta, dict) and "promptTokenCount" in meta:
            prompt = int(meta.get("promptTokenCount") or 0)
            cached = int(meta.get("cachedContentTokenCount") or 0)
            out.usage = TokenUsage(
                input_tokens=max(prompt - cached, 0),
                output_tokens=int(meta.get("candidatesTokenCount") or 0)
                + int(meta.get("thoughtsTokenCount") or 0),
                cache_read_tokens=cached,
            )
        return out


__all__ = ["API_HOST", "GeminiProvider"]
