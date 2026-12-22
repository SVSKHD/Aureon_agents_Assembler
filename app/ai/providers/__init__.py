"""Chat providers beside Claude: Gemini and OpenAI, text only (docs/26-ai-providers.md).

- base.py    shared rules: pricing, redaction, budget reserve/settle, streaming, retries
- gemini.py  the only module that talks to generativelanguage.googleapis.com
- openai.py  the only module that talks to api.openai.com

The catalog below answers GET /api/ai/providers and checks a requested model: a model is
offered only when its provider lists it (models endpoint, cached) AND it has a price. A
provider without a key is shown as not configured, never simulated.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from app.ai.gateway import ClaudeGateway, GatewayError
from app.ai.providers.base import HttpTextProvider, ModelInfo, ProviderNotConfigured, TextResult
from app.ai.providers.gemini import GeminiProvider
from app.ai.providers.openai import OpenAIProvider
from app.core.config import Settings
from app.core.logging import get_logger

log = get_logger("ai.providers")

ProviderId = Literal["anthropic", "google", "openai"]
PROVIDER_IDS: tuple[ProviderId, ...] = ("anthropic", "google", "openai")
NAMES: dict[str, str] = {"anthropic": "Claude", "google": "Gemini", "openai": "GPT"}
LANGUAGES = ("en", "te", "hi")
# Older conversations (Ollama / OpenRouter / the removed Gemini integration) continue on Claude.
LEGACY = frozenset({"ollama", "openrouter", "gemini"})


def effective_provider(stored: str | None) -> ProviderId:
    """The provider a stored conversation answers with now."""
    if stored == "google":
        return "google"
    if stored == "openai":
        return "openai"
    return "anthropic"


def build(settings: Settings, maker: Any) -> dict[str, HttpTextProvider]:
    """The Gemini and OpenAI gateways (both present; `configured` says which have a key)."""
    return {
        "google": GeminiProvider.build(settings, maker),
        "openai": OpenAIProvider.build(settings, maker),
    }


def _claude_name(model_id: str) -> str:
    """claude-opus-5-5 -> Claude Opus 5.5 (the id itself when it does not fit the pattern)."""
    parts = model_id.split("-")
    if len(parts) >= 3 and parts[0] == "claude" and all(p.isdigit() for p in parts[2:]):
        return f"Claude {parts[1].capitalize()} {'.'.join(parts[2:])}"
    return model_id


def _usd(d: Decimal) -> str:
    return f"{d.normalize():f}"


@dataclass(slots=True)
class ProviderModels:
    configured: bool
    reason: str | None
    models: list[ModelInfo]


async def models_of(
    provider: str,
    settings: Settings,
    claude: ClaudeGateway | None,
    others: dict[str, HttpTextProvider],
) -> ProviderModels:
    """The priced models a provider offers now. Failures become a fixed `reason`."""
    if provider == "anthropic":
        if claude is None or not claude.configured:
            return ProviderModels(False, "ANTHROPIC_API_KEY is not set", [])
        try:
            ids = await claude.models()
        except GatewayError as exc:
            log.warning("ai_models_unavailable", provider=provider, error=exc.code)
            return ProviderModels(True, "the model list could not be read", [])
        found = [ModelInfo(i, _claude_name(i)) for i in ids]
    else:
        gw = others.get(provider)
        if gw is None or not gw.configured:
            key = gw.key_setting if gw is not None else "the API key"
            return ProviderModels(False, f"{key} is not set", [])
        try:
            found = await gw.models()
        except GatewayError as exc:
            log.warning("ai_models_unavailable", provider=provider, error=exc.code)
            return ProviderModels(True, "the model list could not be read", [])
    priced = [m for m in found if settings.model_price(provider, m.id) is not None]
    return ProviderModels(True, None, priced)


async def model_available(
    provider: str,
    model: str,
    settings: Settings,
    claude: ClaudeGateway | None,
    others: dict[str, HttpTextProvider],
) -> bool:
    found = await models_of(provider, settings, claude, others)
    return any(m.id == model for m in found.models)


async def catalog(
    settings: Settings,
    claude: ClaudeGateway | None,
    others: dict[str, HttpTextProvider],
) -> dict[str, Any]:
    """The body of GET /api/ai/providers."""
    providers: list[dict[str, Any]] = []
    for pid in PROVIDER_IDS:
        got = await models_of(pid, settings, claude, others)
        default_model = settings.AI_MODEL_MAIN if pid == "anthropic" else None
        rows = []
        for m in got.models:
            price = settings.model_price(pid, m.id)
            assert price is not None
            rows.append(
                {
                    "id": m.id,
                    "name": m.name,
                    "input_usd_per_mtok": _usd(price[0]),
                    "output_usd_per_mtok": _usd(price[1]),
                    "default": m.id == default_model,
                }
            )
        providers.append(
            {
                "id": pid,
                "name": NAMES[pid],
                "configured": got.configured,
                "reason": got.reason,
                "tools": pid == "anthropic",
                "vision": pid == "anthropic",  # attachments go to Claude only, for now
                "models": rows,
            }
        )
    whisper = bool(settings.WHISPER_URL)
    return {
        "default": {"provider": "anthropic", "model": settings.AI_MODEL_MAIN},
        "fast": {"provider": "anthropic", "model": settings.fast_model or None},
        "providers": providers,
        "transcription": {
            "configured": whisper,
            "reason": None if whisper else "WHISPER_URL is not set",
            "languages": list(LANGUAGES),
        },
    }


__all__ = [
    "LEGACY",
    "PROVIDER_IDS",
    "HttpTextProvider",
    "ModelInfo",
    "ProviderId",
    "ProviderModels",
    "ProviderNotConfigured",
    "TextResult",
    "build",
    "catalog",
    "effective_provider",
    "model_available",
    "models_of",
]
