"""OpenAI (Chat Completions): text-only chat (owner decision 2026-12-22).

The ONLY module that talks to api.openai.com (tests/test_ai_gateway.py). No SDK: plain
HTTPS with a Bearer key.

- models: GET /v1/models.
- answer: POST /v1/chat/completions with stream=true and stream_options.include_usage, so the
  last event carries usage: prompt_tokens (prompt_tokens_details.cached_tokens of it read
  from cache) and completion_tokens (reasoning included) as output.
- pictures (Spasta Studio, app/studio/images.py): POST /v1/images/generations, or /v1/images/edits
  with reference pictures. Never repeated here: every call may be billed.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar

import httpx

from app.ai.pricing import TokenUsage, cost_usd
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


IMAGE_TIMEOUT_S = 600.0
MAX_IMAGE_BODY = 200 * 1024 * 1024


class ImageError(Exception):
    """No pictures. `cost`: "none" (refused before any work) or "unknown"."""

    def __init__(self, code: str, message: str, cost: str) -> None:
        super().__init__(message)
        self.code, self.message, self.cost = code, message, cost


@dataclass(frozen=True, slots=True)
class Images:
    pictures: list[bytes]
    model: str | None
    request_id: str | None
    # None = the answer carried no usage: the cost is unknown, not zero.
    usage: TokenUsage | None


async def create_images(
    settings: Settings,
    fields: dict[str, Any],
    references: Sequence[tuple[str, bytes, str]] = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> Images:
    """One request, never repeated. `fields`: model, prompt, n, size, quality, background...;
    `references`: (file name, content, media type) of pictures to work from."""
    if not settings.openai_key:
        raise ImageError("not_configured", "OPENAI_API_KEY is not set.", "none")
    headers = {"authorization": f"Bearer {settings.openai_key}"}
    timeout = httpx.Timeout(IMAGE_TIMEOUT_S, connect=10.0)
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=timeout, headers=headers, follow_redirects=False
        ) as http:
            if references:
                call = http.stream(
                    "POST", f"{BASE}/images/edits",
                    data={k: str(v) for k, v in fields.items()},
                    files=[("image[]", r) for r in references],
                )  # fmt: skip
            else:
                call = http.stream("POST", f"{BASE}/images/generations", json=fields)
            async with call as resp:
                body = bytearray()
                async for piece in resp.aiter_bytes():
                    body += piece
                    if len(body) > MAX_IMAGE_BODY:
                        raise ImageError("bad_answer", "The answer was too large.", "unknown")
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise ImageError("unreachable", "OpenAI could not be reached.", "none") from None
    except httpx.HTTPError as exc:
        why = f"The connection to OpenAI broke ({type(exc).__name__})."
        raise ImageError("no_answer", why, "unknown") from None
    try:
        doc = httpx.Response(200, content=bytes(body)).json()
    except ValueError:
        doc = None
    doc = doc if isinstance(doc, dict) else {}
    if resp.status_code != 200:
        raise _image_error(resp.status_code, doc.get("error"))
    try:
        pictures = [base64.b64decode(d["b64_json"], validate=True) for d in doc["data"]]
    except (KeyError, TypeError, binascii.Error, ValueError):
        pictures = []
    raw, usage = doc.get("usage"), None
    if isinstance(raw, dict) and isinstance(raw.get("output_tokens"), int):
        usage = TokenUsage(int(raw.get("input_tokens") or 0), raw["output_tokens"])
    model = doc.get("model")
    return Images(
        pictures, model if isinstance(model, str) else None, resp.headers.get("x-request-id"), usage
    )


def _image_error(status: int, error: Any) -> ImageError:
    """Only OpenAI's error code is passed on: its message can repeat the request."""
    raw = error.get("code") if isinstance(error, dict) else None
    code = raw if isinstance(raw, str) and raw.replace("_", "").isalnum() else ""
    if status in (401, 403):
        return ImageError("login_refused", "OpenAI refused the API key or its access.", "none")
    if status == 429:
        return ImageError("rate_limited", f"OpenAI's limit is reached ({code or 429}).", "none")
    if status >= 500:
        return ImageError("upstream_error", f"OpenAI answered HTTP {status}.", "unknown")
    if "moderation" in code or "safety" in code:
        # Whether a blocked picture is billed is not documented.
        return ImageError("content_refused", "OpenAI's safety check refused this.", "unknown")
    return ImageError("request_refused", f"OpenAI refused the request ({code or status}).", "none")


def image_cost(settings: Settings, model: str, usage: TokenUsage | None) -> Decimal | None:
    """By AI_MODEL_PRICES; every input token at the one input price. None = unknown."""
    return None if usage is None else cost_usd(settings, model, usage, "openai")


__all__ = [
    "API_HOST",
    "ImageError",
    "Images",
    "OpenAIProvider",
    "create_images",
    "image_cost",
]
