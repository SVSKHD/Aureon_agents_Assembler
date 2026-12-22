"""Gemini and OpenAI gateways (app/ai/providers/): text-only chat over plain HTTPS. No network:
httpx.MockTransport answers in each provider's wire format."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.ai import providers
from app.ai.budget import MemoryUsageStore
from app.ai.gateway import (
    AuthFailed,
    BudgetRefused,
    ClaudeGateway,
    GatewayError,
    ModelNotPriced,
    RateLimited,
    Refused,
)
from app.ai.providers.base import ProviderNotConfigured
from app.ai.providers.gemini import GeminiProvider
from app.ai.providers.openai import OpenAIProvider
from app.core.config import Settings
from tests.fake_claude import FakeClaude

G_KEY = "AIza" + "g" * 35
O_KEY = "sk-proj-" + "o" * 40
PRICES = {
    "gemini-test-pro": {"input": "1", "output": "10"},
    "openai:gpt-test": {"input": "2", "output": "8", "cache_read": "0.5"},
}


def _s(settings: Settings, **kw: Any) -> Settings:
    base = Settings.model_validate(
        {**settings.model_dump(), "AI_MODEL_PRICES": json.dumps(PRICES), "AI_MAX_RETRIES": 2}
    )
    return base.model_copy(
        update={"GEMINI_API_KEY": SecretStr(G_KEY), "OPENAI_API_KEY": SecretStr(O_KEY), **kw}
    )


def _sse(*events: Any, done: bool = False) -> bytes:
    out = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    if done:
        out += "data: [DONE]\n\n"
    return out.encode()


class Script:
    """Answers requests in order; records what was sent."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _gemini(s: Settings, script: Script, store: MemoryUsageStore | None = None) -> GeminiProvider:
    return GeminiProvider(s, store or MemoryUsageStore(), transport=httpx.MockTransport(script))


def _openai(s: Settings, script: Script, store: MemoryUsageStore | None = None) -> OpenAIProvider:
    return OpenAIProvider(s, store or MemoryUsageStore(), transport=httpx.MockTransport(script))


GEMINI_STREAM = _sse(
    {"candidates": [{"content": {"parts": [{"text": "thinking…", "thought": True}]}}]},
    {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hello "}]}}]},
    {
        "candidates": [{"content": {"parts": [{"text": "there."}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 1200,
            "cachedContentTokenCount": 200,
            "candidatesTokenCount": 30,
            "thoughtsTokenCount": 70,
        },
    },
)
OPENAI_STREAM = _sse(
    {"choices": [{"delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
    {"choices": [{"delta": {"content": "Hi"}, "finish_reason": None}]},
    {"choices": [{"delta": {"content": "!"}, "finish_reason": "stop"}]},
    {
        "choices": [],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
    },
    done=True,
)
MSGS = [
    {"role": "user", "content": "Customer: Ravi Kumar asked about filters"},
    {"role": "assistant", "content": "Noted."},
    {"role": "user", "content": "Summarise."},
]


async def _stream(gw: Any, **kw: Any) -> Any:
    args: dict[str, Any] = {
        "agent": "general",
        "budget": "chat",
        "system": "You are a test.",
        "messages": MSGS,
        "model": "gemini-test-pro" if isinstance(gw, GeminiProvider) else "gpt-test",
    }
    return await gw.stream(**{**args, **kw})


async def test_gemini_streams_text_settles_usage_and_hides_thoughts(settings: Settings) -> None:
    s = _s(settings)
    script = Script(httpx.Response(200, content=GEMINI_STREAM))
    store = MemoryUsageStore()
    got: list[str] = []

    async def on_text(t: str) -> None:
        got.append(t)

    res = await _stream(_gemini(s, script, store), on_text=on_text)
    assert res.text == "Hello there." and got == ["Hello ", "there."]
    assert res.stop_reason == "end_turn" and res.provider == "google"
    req = script.requests[0]
    assert req.url.host == "generativelanguage.googleapis.com"
    assert req.url.path == "/v1beta/models/gemini-test-pro:streamGenerateContent"
    assert req.url.params["alt"] == "sse" and "key" not in req.url.params  # key in a header
    assert req.headers["x-goog-api-key"] == G_KEY
    body = json.loads(req.content)
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    assert body["contents"][0]["parts"][0]["text"] == "Customer: [NAME] asked about filters"
    assert body["systemInstruction"]["parts"][0]["text"] == "You are a test."
    # 1000 input at $1, 200 cached at $0.1, 100 output (30 + 70 thinking) at $10.
    want = (Decimal(1000) * 1 + Decimal(200) * Decimal("0.1") + Decimal(100) * 10) / 1_000_000
    assert res.cost_usd == want.quantize(Decimal("0.000001"))
    (_, reserved, settled) = store.rows[res.usage_id]
    assert settled is not None and settled.outcome == "ok" and reserved >= res.cost_usd
    assert (settled.input_tokens, settled.output_tokens, settled.cache_read_tokens) == (
        1000,
        100,
        200,
    )


async def test_openai_streams_with_usage(settings: Settings) -> None:
    s = _s(settings)
    script = Script(httpx.Response(200, content=OPENAI_STREAM, headers={"x-request-id": "req_1"}))
    store = MemoryUsageStore()
    res = await _stream(_openai(s, script, store))
    assert res.text == "Hi!"
    req = script.requests[0]
    assert str(req.url) == "https://api.openai.com/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {O_KEY}"
    body = json.loads(req.content)
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
    assert body["messages"][0] == {"role": "system", "content": "You are a test."}
    assert "tools" not in body  # text only
    # 600 input at $2, 400 cached at $0.5, 50 output at $8 ("openai:" prefixed price).
    want = (Decimal(600) * 2 + Decimal(400) * Decimal("0.5") + Decimal(50) * 8) / 1_000_000
    assert res.cost_usd == want.quantize(Decimal("0.000001"))
    settled = store.rows[res.usage_id][2]
    assert settled is not None and settled.request_id == "req_1"


async def test_unpriced_model_is_never_called(settings: Settings) -> None:
    script = Script()
    with pytest.raises(ModelNotPriced):
        await _stream(_openai(_s(settings), script), model="gpt-unpriced")
    assert script.requests == []


async def test_no_key_is_provider_not_configured(settings: Settings) -> None:
    gw = GeminiProvider(settings, MemoryUsageStore())
    assert not gw.configured
    with pytest.raises(ProviderNotConfigured) as info:
        await _stream(gw)
    assert info.value.code == "provider_not_configured"
    assert G_KEY not in repr(_gemini(_s(settings), Script()))


async def test_budget_refusal_sends_nothing(settings: Settings) -> None:
    s = _s(settings, AI_AGENT_BUDGETS_USD={"chat": Decimal("0.0001")})
    script = Script()
    with pytest.raises(BudgetRefused):
        await _stream(_gemini(s, script))
    assert script.requests == []


async def test_retries_before_first_byte_then_succeeds(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_wait(self: Any, attempt: int) -> None:
        return None

    monkeypatch.setattr(OpenAIProvider, "_backoff", no_wait)
    script = Script(
        httpx.Response(503),
        httpx.ConnectError("down"),
        httpx.Response(200, content=OPENAI_STREAM),
    )
    res = await _stream(_openai(_s(settings), script))
    assert res.text == "Hi!" and len(script.requests) == 3


async def test_no_retry_after_partial_output(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield _sse({"choices": [{"delta": {"content": "par"}}]})
            raise httpx.ReadError("cut")

    script = Script(httpx.Response(200, stream=Broken()), httpx.Response(200, content=b""))
    store = MemoryUsageStore()
    with pytest.raises(GatewayError) as info:
        await _stream(_openai(_s(settings), script, store))
    assert info.value.code == "unreachable" and len(script.requests) == 1
    (_, reserved, settled) = next(iter(store.rows.values()))
    assert settled is not None and settled.outcome == "error"
    assert settled.cost_usd == reserved  # output reached the user: billed on the safe side


@pytest.mark.parametrize(
    ("status", "exc", "code"),
    [
        (429, RateLimited, "rate_limited"),
        (401, AuthFailed, "ai_auth_failed"),
        (500, GatewayError, "upstream_error"),
        (400, GatewayError, "bad_request"),
    ],
)
async def test_errors_are_translated_and_settled(
    settings: Settings, status: int, exc: type[Exception], code: str
) -> None:
    s = _s(settings, AI_MAX_RETRIES=0)
    secret_body = json.dumps({"error": {"message": f"bad key {G_KEY}"}}).encode()
    store = MemoryUsageStore()
    with pytest.raises(exc) as info:
        await _stream(_gemini(s, Script(httpx.Response(status, content=secret_body)), store))
    assert getattr(info.value, "code", None) == code
    assert G_KEY not in str(info.value)  # fixed text, never the provider's body
    settled = next(iter(store.rows.values()))[2]
    assert settled is not None and settled.error == code and settled.cost_usd == 0


async def test_timeout(settings: Settings) -> None:
    s = _s(settings, AI_MAX_RETRIES=0)
    script = Script(httpx.ReadTimeout("slow"))
    with pytest.raises(GatewayError) as info:
        await _stream(_openai(s, script))
    assert info.value.code == "timeout"


async def test_safety_block_is_refused(settings: Settings) -> None:
    blocked = _sse({"promptFeedback": {"blockReason": "SAFETY"}})
    store = MemoryUsageStore()
    with pytest.raises(Refused):
        await _stream(_gemini(_s(settings), Script(httpx.Response(200, content=blocked)), store))
    settled = next(iter(store.rows.values()))[2]
    assert settled is not None and settled.outcome == "refused"


async def test_missing_usage_keeps_the_worst_case(settings: Settings) -> None:
    no_usage = _sse({"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}, done=True)
    store = MemoryUsageStore()
    res = await _stream(_openai(_s(settings), Script(httpx.Response(200, content=no_usage)), store))
    (_, reserved, settled) = store.rows[res.usage_id]
    assert settled is not None and settled.cost_usd == reserved > 0


async def test_cancel_settles_at_the_reservation(settings: Settings) -> None:
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield _sse({"choices": [{"delta": {"content": "a"}}]})
            await asyncio.sleep(30)
            yield b""

    store = MemoryUsageStore()
    gw = _openai(_s(settings), Script(httpx.Response(200, stream=Slow())), store)
    task = asyncio.create_task(_stream(gw))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (_, reserved, settled) = next(iter(store.rows.values()))
    assert settled is not None and settled.error == "cancelled" and settled.cost_usd == reserved


async def test_model_lists_are_paged_filtered_and_cached(settings: Settings) -> None:
    page1 = {
        "models": [
            {
                "name": "models/gemini-test-pro",
                "displayName": "Gemini Test Pro",
                "supportedGenerationMethods": ["generateContent", "countTokens"],
            },
            {"name": "models/embedding-x", "supportedGenerationMethods": ["embedContent"]},
        ],
        "nextPageToken": "p2",
    }
    page2 = {
        "models": [
            {"name": "models/gemini-unpriced", "supportedGenerationMethods": ["generateContent"]}
        ]
    }
    script = Script(httpx.Response(200, json=page1), httpx.Response(200, json=page2))
    gw = _gemini(_s(settings), script)
    ids = [m.id for m in await gw.models()]
    assert ids == ["gemini-test-pro", "gemini-unpriced"]
    assert script.requests[1].url.params["pageToken"] == "p2"
    assert [m.id for m in await gw.models()] == ids and len(script.requests) == 2  # cached


async def test_catalog_lists_only_priced_models_and_never_simulates(settings: Settings) -> None:
    s = _s(settings, OPENAI_API_KEY=None, WHISPER_URL="")
    script = Script(
        httpx.Response(
            200,
            json={
                "models": [
                    {"name": "models/gemini-test-pro", "supportedGenerationMethods": [
                        "generateContent"]},
                    {"name": "models/gemini-unpriced", "supportedGenerationMethods": [
                        "generateContent"]},
                ]
            },
        )
    )  # fmt: skip
    others = {"google": _gemini(s, script), "openai": OpenAIProvider(s, MemoryUsageStore())}
    claude = ClaudeGateway(
        s.model_copy(update={"ANTHROPIC_API_KEY": SecretStr("sk-ant-api03-" + "k" * 40)}),
        MemoryUsageStore(),
        client=FakeClaude(models=["claude-opus-5-5", "claude-haiku-5-5", "claude-unpriced-9"]),
    )
    body = await providers.catalog(s, claude, others)
    by = {p["id"]: p for p in body["providers"]}
    assert [m["id"] for m in by["anthropic"]["models"]] == ["claude-haiku-5-5", "claude-opus-5-5"]
    opus = by["anthropic"]["models"][1]
    assert opus == {
        "id": "claude-opus-5-5",
        "name": "Claude Opus 5.5",
        "input_usd_per_mtok": "4",
        "output_usd_per_mtok": "20",
        "default": True,
    }
    assert by["anthropic"]["tools"] is True and by["google"]["tools"] is False
    assert [m["id"] for m in by["google"]["models"]] == ["gemini-test-pro"]
    assert by["openai"] == {"id": "openai", "name": "GPT", "configured": False,
                            "reason": "OPENAI_API_KEY is not set", "tools": False,
                            "vision": False, "models": []}  # fmt: skip
    assert body["default"] == {"provider": "anthropic", "model": "claude-opus-5-5"}
    assert body["fast"] == {"provider": "anthropic", "model": "claude-haiku-5-5"}
    assert body["transcription"]["configured"] is False
    assert body["transcription"]["reason"] == "WHISPER_URL is not set"
    assert O_KEY not in json.dumps(body) and G_KEY not in json.dumps(body)


async def test_a_failing_model_list_is_a_fixed_reason(settings: Settings) -> None:
    s = _s(settings)
    others = {
        "google": _gemini(s, Script(httpx.Response(500, content=b"secret detail"))),
        "openai": _openai(s, Script(httpx.Response(200, json={"data": [{"id": "gpt-test"}]}))),
    }
    got = await providers.models_of("google", s, None, others)
    assert got.configured and got.reason == "the model list could not be read"
    assert got.models == []
    assert await providers.model_available("openai", "gpt-test", s, None, others)


def test_model_prices_have_no_built_in_gemini_or_openai(settings: Settings) -> None:
    assert settings.model_price("google", "gemini-2.5-pro") is None
    assert settings.model_price("openai", "gpt-5") is None
    assert settings.model_price("anthropic", "claude-opus-5-5") is not None
    s = _s(settings)
    assert s.model_price("openai", "gpt-test") == (Decimal(2), Decimal(8), Decimal("0.5"))
    assert s.model_price("google", "gemini-test-pro") == (Decimal(1), Decimal(10), Decimal("0.1"))


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("http://whisper:8000", True),
        ("http://10.0.0.5:9000/", True),
        ("http://127.0.0.1:8000", True),
        ("https://stt.internal", True),
        ("https://api.example.com", False),
        ("http://8.8.8.8", False),
        ("http://user:pw@whisper:8000", False),
        ("ftp://whisper", False),
    ],
)
def test_whisper_url_must_be_internal(settings: Settings, url: str, ok: bool) -> None:
    data = {**settings.model_dump(), "WHISPER_URL": url}
    if ok:
        assert Settings.model_validate(data).WHISPER_URL == url.rstrip("/")
    else:
        with pytest.raises(ValueError, match="WHISPER_URL"):
            Settings.model_validate(data)


async def test_a_failed_model_list_is_not_asked_again_at_once(settings: Settings) -> None:
    script = Script(httpx.Response(503), httpx.Response(200, json={"data": [{"id": "gpt-test"}]}))
    gw = _openai(_s(settings), script)
    for _ in range(3):
        with pytest.raises(GatewayError):
            await gw.models()
    assert len(script.requests) == 1
    gw._models_failed = None  # the 30 s are over
    assert [m.id for m in await gw.models()] == ["gpt-test"]
