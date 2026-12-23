"""What the Gemini and OpenAI gateways share (docs/26-ai-providers.md).

Text only, no tools. Every call, in order, the same rules as the Claude gateway:

1. The model must be priced for this provider (Settings.model_price: AI_MODEL_PRICES only,
   no built-in price), or nothing is sent.
2. Redaction (app/ai/redact.py) of the system prompt and every user turn.
3. The worst-case cost is reserved against the monthly and chat caps (app/ai/budget.py); a
   call that could cross either is refused and nothing is sent.
4. A streaming HTTPS request (httpx; no provider SDK). Retries with exponential backoff on
   connection errors, 408/409/429 and 5xx, but only before the first byte of the answer:
   never after partial output. The whole call is bounded by AI_TIMEOUT_SECONDS.
5. The reservation is settled with the reported usage (input, output, cached tokens) and its
   cost. A stream that ends without usage, or a call the user cancelled, keeps its reserved
   worst case (the safe side). Never any content in the logs; keys never leave this module.

Each subclass names its own host; tests/test_ai_gateway.py fails if any other module does.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar

import httpx

from app.ai.budget import BudgetExceeded, PgUsageStore, Settlement, UsageStore
from app.ai.gateway import (
    AuthFailed,
    BudgetRefused,
    GatewayError,
    ModelNotPriced,
    NotConfigured,
    RateLimited,
    Refused,
    Timeout,
)
from app.ai.pricing import NotPriced, TokenUsage, cost_usd, worst_case_usd
from app.ai.python_only import check_model_call_allowed
from app.ai.redact import Redactor
from app.core.config import Settings
from app.core.logging import get_logger

log = get_logger("ai.providers")

OnText = Callable[[str], Awaitable[None]]
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")  # ai.usage.model is 64
RETRY_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
MAX_PAGES = 10
FAILURE_TTL_SECONDS = 30.0


class ProviderNotConfigured(NotConfigured):
    code = "provider_not_configured"


@dataclass(frozen=True, slots=True)
class ModelInfo:
    id: str
    name: str


@dataclass(slots=True)
class Chunk:
    """What one streamed event carried."""

    text: str = ""
    usage: TokenUsage | None = None
    finish: str | None = None
    refused: bool = False
    model: str | None = None  # the model id the provider says answered, when it says


@dataclass(slots=True)
class TextResult:
    text: str
    cost_usd: Decimal
    usage: TokenUsage
    stop_reason: str
    latency_ms: int
    usage_id: int
    model: str
    provider: str


class _Status(Exception):
    """A non-200 answer (its body is never kept)."""

    def __init__(self, status: int, request_id: str | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status, self.request_id = status, request_id


def _messages_chars(system: str, messages: Sequence[dict[str, Any]]) -> int:
    return len(system) + sum(len(str(m.get("content", ""))) + 20 for m in messages)


class HttpTextProvider:
    """A text-only chat provider over HTTPS. Subclasses fill in the wire format."""

    id: ClassVar[str] = ""
    name: ClassVar[str] = ""
    key_setting: ClassVar[str] = ""

    def __init__(
        self,
        settings: Settings,
        store: UsageStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self._key = self._key_of(settings)
        self._http: httpx.AsyncClient | None = None
        if self._key:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.AI_TIMEOUT_SECONDS, connect=10.0),
                transport=transport,
                follow_redirects=False,
            )
        self._models: tuple[float, list[ModelInfo]] | None = None
        self._models_failed: tuple[float, GatewayError] | None = None

    @classmethod
    def build(cls, settings: Settings, maker: Any) -> HttpTextProvider:
        return cls(settings, PgUsageStore(maker))

    # --- what a subclass provides ------------------------------------------------------

    @staticmethod
    def _key_of(settings: Settings) -> str:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _models_url(self, page_token: str | None) -> str:
        raise NotImplementedError

    def _parse_models(self, body: Any) -> tuple[list[ModelInfo], str | None]:
        raise NotImplementedError

    def _request(
        self, model: str, system: str, messages: Sequence[dict[str, Any]], max_tokens: int
    ) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError

    def _chunk(self, data: Any) -> Chunk:
        raise NotImplementedError

    # --- shared ------------------------------------------------------------------------

    def __repr__(self) -> str:  # never the key
        return f"{type(self).__name__}(configured={self.configured})"

    @property
    def configured(self) -> bool:
        return self._http is not None

    @property
    def not_configured_reason(self) -> str:
        return f"{self.key_setting} is not set"

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()

    def _error(self, status: int) -> GatewayError:
        if status in (401, 403):
            return AuthFailed(f"the {self.name} API key was refused")
        if status == 429:
            return RateLimited(f"{self.name} is rate-limiting this key; try again shortly")
        if status in (408, 504):
            return Timeout(f"{self.name} did not answer in time")
        err = GatewayError(f"{self.name} returned HTTP {status}")
        err.code = "bad_request" if status < 500 else "upstream_error"
        return err

    def _translate(self, exc: BaseException) -> GatewayError:
        if isinstance(exc, GatewayError):
            return exc
        if isinstance(exc, _Status):
            return self._error(exc.status)
        if isinstance(exc, TimeoutError | httpx.TimeoutException):
            return Timeout(f"{self.name} did not answer in time")
        if isinstance(exc, httpx.TransportError):
            err = GatewayError(f"{self.name} could not be reached")
            err.code = "unreachable"
            return err
        if isinstance(exc, ValueError):
            err = GatewayError(f"{self.name} sent an unreadable answer")
            err.code = "upstream_error"
            return err
        return GatewayError(f"{self.name} call failed ({type(exc).__name__})")

    async def _backoff(self, attempt: int) -> None:
        await asyncio.sleep(min(8.0, 0.5 * 2**attempt) * (0.75 + random.random() / 2))  # noqa: S311

    async def list_models(self) -> list[ModelInfo]:
        """Every model the key can use, as the provider reports it (spends no tokens)."""
        if self._http is None:
            raise ProviderNotConfigured(self.not_configured_reason)
        out: list[ModelInfo] = []
        token: str | None = None
        try:
            for _ in range(MAX_PAGES):
                resp = await self._http.get(self._models_url(token), headers=self._headers())
                if resp.status_code != 200:
                    raise _Status(resp.status_code)
                found, token = self._parse_models(resp.json())
                out.extend(m for m in found if MODEL_ID.match(m.id))
                if not token:
                    break
        except Exception as exc:
            raise self._translate(exc) from None
        return sorted({m.id: m for m in out}.values(), key=lambda m: m.id)

    async def models(self, ttl_seconds: float | None = None) -> list[ModelInfo]:
        """list_models(), reused for AI_PROVIDER_MODELS_TTL_SECONDS; a failure is remembered
        for FAILURE_TTL_SECONDS, so a provider outage is not asked again on every request."""
        ttl = self.settings.AI_PROVIDER_MODELS_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        now = time.monotonic()
        if self._models is not None and now - self._models[0] < ttl:
            return list(self._models[1])
        if self._models_failed is not None and now - self._models_failed[0] < FAILURE_TTL_SECONDS:
            raise self._models_failed[1]
        try:
            found = await self.list_models()
        except GatewayError as exc:
            self._models_failed = (now, exc)
            raise
        self._models, self._models_failed = (now, found), None
        return list(found)

    async def _events(self, resp: httpx.Response) -> AsyncIterator[Any]:
        """Server-sent events: the JSON of each `data:` line ([DONE] ends the stream)."""
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                return
            yield json.loads(payload)

    async def stream(
        self,
        *,
        agent: str,
        budget: str,
        system: str,
        messages: Sequence[dict[str, Any]],
        model: str,
        max_tokens: int | None = None,
        on_text: OnText | None = None,
        conversation_id: object | None = None,
        redactor: Redactor | None = None,
    ) -> TextResult:
        """One streamed answer. `messages` are plain text turns: {"role": "user" |
        "assistant", "content": str}."""
        check_model_call_allowed("http_provider.stream")
        if self._http is None:
            raise ProviderNotConfigured(self.not_configured_reason)
        s = self.settings
        if not MODEL_ID.match(model):
            raise ModelNotPriced(f"{model[:80]!r} is not a model id")
        max_tokens = max_tokens or s.AI_MAX_OUTPUT_TOKENS
        red = redactor or Redactor()
        system_text = red.text(system)
        sent = red.messages([{"role": m["role"], "content": str(m["content"])} for m in messages])
        try:
            estimate = worst_case_usd(
                s, model, _messages_chars(system_text, sent), max_tokens, self.id
            )
        except NotPriced:
            raise ModelNotPriced(f"{model} has no price (AI_MODEL_PRICES): never called") from None
        try:
            rid = await self.store.reserve(
                s, agent=agent, budget=budget, model=model, estimate=estimate,
                conversation_id=conversation_id, provider=self.id,
            )  # fmt: skip
        except BudgetExceeded as exc:
            log.warning("ai_budget_refused", provider=self.id, budget=budget, cap=exc.cap)
            raise BudgetRefused(str(exc)) from None

        url, body = self._request(model, system_text, sent, max_tokens)
        t0 = time.monotonic()
        settled = Settlement(outcome="error")
        parts: list[str] = []
        usage: TokenUsage | None = None
        finish: str | None = None
        answered_by: str | None = None
        refused = False
        try:
            async with asyncio.timeout(s.AI_TIMEOUT_SECONDS):
                attempt = 0
                while True:
                    try:
                        async with self._http.stream(
                            "POST", url, headers=self._headers(), json=body
                        ) as resp:
                            if resp.status_code != 200:
                                await resp.aread()  # the body is never logged or returned
                                raise _Status(resp.status_code, resp.headers.get("x-request-id"))
                            settled.request_id = resp.headers.get("x-request-id")
                            async for data in self._events(resp):
                                c = self._chunk(data)
                                if c.text:
                                    parts.append(c.text)
                                    if on_text is not None:
                                        await on_text(c.text)
                                usage = c.usage or usage
                                finish = c.finish or finish
                                answered_by = c.model or answered_by
                                refused = refused or c.refused
                        break
                    except (_Status, httpx.TransportError) as exc:
                        retryable = not isinstance(exc, _Status) or exc.status in RETRY_STATUSES
                        if parts or not retryable or attempt >= s.AI_MAX_RETRIES:
                            raise
                        attempt += 1
                        await self._backoff(attempt)
            text = "".join(parts).strip()
            stop = "refusal" if refused else (finish or "end_turn")
            known = usage is not None
            if usage is None:
                # No usage reported: keep the worst case (the safe side), flagged unknown.
                cost, usage = estimate, TokenUsage()
            else:
                cost = cost_usd(s, model, usage, self.id)
            settled = Settlement(
                outcome="refused" if refused else "ok",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cost_usd=cost,
                request_id=settled.request_id,
                stop_reason=stop[:32],
                response_model=answered_by,
                tokens_known=known,
                cost_known=known,
            )
        except asyncio.CancelledError:
            settled = Settlement(
                outcome="error",
                cost_usd=estimate,
                error="cancelled",
                tokens_known=False,
                cost_known=False,
                response_model=answered_by,
            )
            raise
        except Exception as exc:
            err = self._translate(exc)
            settled.error = err.code
            settled.response_model = answered_by
            settled.tokens_known = settled.cost_known = False  # no usage: unknown, not zero
            if parts:  # output already reached the user: bill it on the safe side
                settled.cost_usd = estimate
            raise err from None
        finally:
            settled.latency_ms = int((time.monotonic() - t0) * 1000)
            try:
                await asyncio.shield(self.store.settle(rid, settled))
            except Exception as exc:  # the reservation keeps its worst case: safe side
                log.error("ai_usage_not_settled", provider=self.id, error=type(exc).__name__)
            log.info(
                "ai_call",
                provider=self.id,
                agent=agent,
                budget=budget,
                model=model,
                outcome=settled.outcome,
                input_tokens=settled.input_tokens,
                output_tokens=settled.output_tokens,
                cache_read_tokens=settled.cache_read_tokens,
                cost_usd=str(settled.cost_usd),
                latency_ms=settled.latency_ms,
                request_id=settled.request_id,
                error=settled.error,
            )
        if refused and not text:
            raise Refused(f"{self.name} declined this request")
        return TextResult(
            text=text,
            cost_usd=settled.cost_usd,
            usage=usage,
            stop_reason=stop,
            latency_ms=settled.latency_ms,
            usage_id=rid,
            model=model,
            provider=self.id,
        )


__all__ = [
    "Chunk",
    "HttpTextProvider",
    "ModelInfo",
    "ProviderNotConfigured",
    "TextResult",
]
