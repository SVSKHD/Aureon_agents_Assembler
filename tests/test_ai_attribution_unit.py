"""AI invocation attribution (Phase 2, docs/platform/AI_INVOCATION_ATTRIBUTION.md): the usage
store records the bound trace context and declared purpose; settlements carry the answering
model and whether tokens / cost are known; the Claude CLI writes a usage row; every call site
declares why it calls; forbid_model_calls() catches every model path. No network, no DB."""

from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import pytest
from pydantic import SecretStr

from app.ai import assist, chat, loop
from app.ai.attribution import FORBIDDEN_MESSAGE, forbid_model_calls
from app.ai.budget import MemoryUsageStore, Settlement, UsageAttribution, attribution
from app.ai.gateway import ClaudeGateway, GatewayError
from app.ai.redact import Redactor
from app.ai.voice import ClaudeVoiceClient
from app.core.config import Settings
from app.integrations.claude_cli import (
    CLI_DEFAULT_MODEL,
    ClaudeCLI,
    CLIResult,
    cli_usage,
    requested_model,
)
from app.plugins.context import (
    AiCategory,
    AiNecessity,
    AiPurpose,
    TraceContext,
    ai_purpose,
    bind,
    current,
)
from tests.fake_claude import FakeClaude, text_reply
from tests.test_ai_providers import OPENAI_STREAM, Script, _gemini, _openai, _sse, _stream
from tests.test_ai_providers import _s as _prov_settings

KEY = "sk-ant-api03-" + "k" * 40


def _s(settings: Settings, **kw: Any) -> Settings:
    return settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY), **kw})


async def _call(gw: ClaudeGateway, **kw: Any) -> Any:
    args: dict[str, Any] = {
        "agent": "general",
        "budget": "chat",
        "system": "You are a test.",
        "messages": [{"role": "user", "content": "hello"}],
    }
    return await gw.call(**{**args, **kw})


def _attr(store: MemoryUsageStore, rid: int) -> UsageAttribution:
    a = store.meta[rid]["attribution"]
    assert isinstance(a, UsageAttribution)
    return a


def _trace(**kw: Any) -> TraceContext:
    return TraceContext(
        correlation_id=uuid.uuid4(),
        workflow_id="wf.demo",
        workflow_version=3,
        run_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        execution_id=uuid.uuid4(),
        retry_count=2,
        **kw,
    )


# --- the store reads the trace context ---------------------------------------------------------


async def test_attribution_inside_a_bound_step_and_declared_purpose(settings: Settings) -> None:
    store = MemoryUsageStore()
    gw = ClaudeGateway(_s(settings), store, client=FakeClaude([text_reply("ok")]))
    t = _trace()
    with (
        bind(t),
        ai_purpose(AiPurpose.error_diagnosis, AiNecessity.optional),
    ):
        res = await _call(gw)
    a = _attr(store, res.usage_id)
    assert a.provider == "anthropic"
    assert (a.correlation_id, a.workflow_id, a.workflow_version) == (t.correlation_id, "wf.demo", 3)
    assert (a.run_id, a.step_id, a.execution_id, a.retry_count) == (
        t.run_id,
        t.step_id,
        t.execution_id,
        2,
    )
    # ai_purpose inside a run defaults the category to `workflow`.
    assert (a.purpose, a.necessity, a.category) == ("error_diagnosis", "optional", "workflow")
    assert current() is None  # nothing leaks out of the block


async def test_no_context_is_unspecified_other(settings: Settings) -> None:
    store = MemoryUsageStore()
    gw = ClaudeGateway(_s(settings), store, client=FakeClaude([text_reply("ok")]))
    res = await _call(gw)
    a = _attr(store, res.usage_id)
    assert a == UsageAttribution(provider="anthropic")
    assert (a.purpose, a.necessity, a.category) == ("unspecified", "required", "other")
    assert a.correlation_id is None and a.run_id is None


def test_a_bound_run_without_a_declaration_is_unspecified_workflow() -> None:
    t = _trace()
    with bind(t):
        a = attribution()
    assert (a.purpose, a.category, a.run_id) == ("unspecified", "workflow", t.run_id)
    with bind(TraceContext(correlation_id=uuid.uuid4())):
        assert attribution().category == "other"


def test_providers_map_to_the_usage_check_constraint() -> None:
    assert attribution("google").provider == "gemini"  # GeminiProvider.id is "google"
    assert attribution("openai").provider == "openai"
    assert attribution("claude_cli").provider == "claude_cli"
    with pytest.raises(ValueError):
        attribution("mystery")


# --- settlements: answering model, known / unknown ---------------------------------------------


async def test_response_model_differs_from_the_requested_model(settings: Settings) -> None:
    store = MemoryUsageStore()
    fake = FakeClaude([text_reply("ok", model="claude-opus-5-5-20261101")])
    gw = ClaudeGateway(_s(settings), store, client=fake)
    res = await _call(gw, model="claude-opus-5-5")
    settled = store.rows[res.usage_id][2]
    assert settled is not None and settled.outcome == "ok"
    assert store.meta[res.usage_id]["model"] == "claude-opus-5-5"  # pricing keys on this
    assert settled.response_model == "claude-opus-5-5-20261101"
    assert settled.tokens_known and settled.cost_known
    assert settled.cost_usd == res.cost_usd > 0


async def test_refusal_is_known(settings: Settings) -> None:
    store = MemoryUsageStore()
    fake = FakeClaude([text_reply("no", stop_reason="refusal")])
    gw = ClaudeGateway(_s(settings), store, client=fake)
    with pytest.raises(GatewayError):
        await _call(gw)
    (_, _, settled) = store.rows[1]
    assert settled is not None and settled.outcome == "refused"
    assert settled.tokens_known and settled.cost_known


async def test_error_before_a_response_is_unknown_not_zero(settings: Settings) -> None:
    store = MemoryUsageStore()
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    fake = FakeClaude([anthropic.APIConnectionError(request=req)])
    gw = ClaudeGateway(_s(settings), store, client=fake)
    with pytest.raises(GatewayError):
        await _call(gw)
    (_, reserved, settled) = store.rows[1]
    assert settled is not None and settled.outcome == "error" and settled.error == "unreachable"
    assert settled.tokens_known is False and settled.cost_known is False
    assert settled.response_model is None
    assert reserved > 0  # the reservation that was held is still on the row


async def test_cancelled_keeps_worst_case_flagged_unknown(settings: Settings) -> None:
    store = MemoryUsageStore()
    started = asyncio.Event()

    class Slow(FakeClaude):
        pass

    fake = Slow([text_reply("partial")])

    async def on_text(_: str) -> None:
        started.set()
        await asyncio.sleep(10)

    gw = ClaudeGateway(_s(settings), store, client=fake)
    task = asyncio.create_task(_call(gw, on_text=on_text))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (_, reserved, settled) = store.rows[1]
    assert settled is not None and settled.error == "cancelled"
    assert settled.cost_usd == reserved and not settled.tokens_known and not settled.cost_known


# --- Gemini / OpenAI --------------------------------------------------------------------------


GEMINI_WITH_VERSION = _sse(
    {
        "candidates": [{"content": {"parts": [{"text": "Hi."}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10},
        "modelVersion": "gemini-test-pro-002",
    },
)


async def test_gemini_row_carries_provider_and_response_model(settings: Settings) -> None:
    store = MemoryUsageStore()
    script = Script(httpx.Response(200, content=GEMINI_WITH_VERSION))
    with ai_purpose(AiPurpose.human_reasoning, AiNecessity.user_requested, AiCategory.chat):
        res = await _stream(_gemini(_prov_settings(settings), script, store))
    a = _attr(store, res.usage_id)
    assert a.provider == "gemini" and a.purpose == "human_reasoning" and a.category == "chat"
    settled = store.rows[res.usage_id][2]
    assert settled is not None and settled.response_model == "gemini-test-pro-002"
    assert settled.tokens_known and settled.cost_known


async def test_openai_row_carries_provider_and_response_model(settings: Settings) -> None:
    store = MemoryUsageStore()
    stream = OPENAI_STREAM.replace(b'"choices": []', b'"model": "gpt-test-2026", "choices": []')
    script = Script(httpx.Response(200, content=stream))
    res = await _stream(_openai(_prov_settings(settings), script, store))
    assert _attr(store, res.usage_id).provider == "openai"
    settled = store.rows[res.usage_id][2]
    assert settled is not None and settled.response_model == "gpt-test-2026"
    assert settled.tokens_known and settled.cost_known


async def test_provider_stream_without_usage_is_unknown(settings: Settings) -> None:
    store = MemoryUsageStore()
    body = _sse({"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]}, done=True)
    script = Script(httpx.Response(200, content=body))
    res = await _stream(_openai(_prov_settings(settings), script, store))
    (_, reserved, settled) = store.rows[res.usage_id]
    assert settled is not None and settled.outcome == "ok"
    assert not settled.tokens_known and not settled.cost_known
    assert settled.cost_usd == reserved  # worst case kept, flagged unknown


async def test_provider_error_before_response_is_unknown(settings: Settings) -> None:
    store = MemoryUsageStore()
    script = Script(httpx.Response(401))
    with pytest.raises(GatewayError):
        await _stream(_openai(_prov_settings(settings), script, store))
    settled = store.rows[1][2]
    assert settled is not None and settled.outcome == "error"
    assert not settled.tokens_known and not settled.cost_known


# --- the Claude CLI ---------------------------------------------------------------------------


ENVELOPE = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": '{"verdict": "APPROVED"}',
    "total_cost_usd": 0.0421,
    "usage": {"input_tokens": 9, "output_tokens": 9},
    "modelUsage": {
        "claude-haiku-5-5": {"inputTokens": 50, "outputTokens": 5},
        "claude-sonnet-5-5": {
            "inputTokens": 1200,
            "outputTokens": 300,
            "cacheReadInputTokens": 400,
            "cacheCreationInputTokens": 100,
        },
    },
}


def _cli(settings: Settings, result: CLIResult | Exception, **kw: Any) -> ClaudeCLI:
    async def runner(*_a: Any) -> CLIResult:
        if isinstance(result, Exception):
            raise result
        return result

    return ClaudeCLI(settings.model_copy(update=kw), runner=runner)


def _res(stdout: str, exit_code: int | None = 0, timed_out: bool = False) -> CLIResult:
    return CLIResult(exit_code, stdout, "", 1234, timed_out)


def test_cli_usage_parses_the_json_envelope() -> None:
    u = cli_usage(json.dumps(ENVELOPE))
    # modelUsage summed over models (preferred to the top-level `usage`).
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens) == (
        1250,
        305,
        400,
        100,
    )
    assert u.cost_usd == Decimal("0.042100") and u.model == "claude-sonnet-5-5"
    only_usage = {**ENVELOPE, "modelUsage": None}
    assert cli_usage(json.dumps(only_usage)).output_tokens == 9
    assert cli_usage("not json").output_tokens is None
    assert cli_usage(json.dumps({"verdict": "APPROVED"})).cost_usd is None
    assert cli_usage(json.dumps([{"type": "x"}, ENVELOPE])).model == "claude-sonnet-5-5"
    assert requested_model(["-p"]) == CLI_DEFAULT_MODEL
    assert requested_model(["--model", "opus"]) == "opus"
    assert requested_model(["--model=sonnet"]) == "sonnet"


async def test_cli_run_writes_a_usage_row_with_real_numbers(settings: Settings) -> None:
    store = MemoryUsageStore()
    cli = _cli(settings, _res(json.dumps(ENVELOPE)))
    with ai_purpose(AiPurpose.code_review, AiNecessity.user_requested, AiCategory.devops):
        res = await cli.run("prompt", "/bin/claude", store=store)
    assert res.ok and list(store.rows) == [1]
    budget, cost, settled = store.rows[1]
    assert budget == "reserve" and settled is not None and settled.outcome == "ok"
    assert cost == settled.cost_usd == Decimal("0.042100")
    assert settled.tokens_known and settled.cost_known and settled.output_tokens == 305
    assert settled.response_model == "claude-sonnet-5-5" and settled.latency_ms == 1234
    meta = store.meta[1]
    assert meta["agent"] == "claude_review" and meta["model"] == CLI_DEFAULT_MODEL
    a = meta["attribution"]
    assert (a.provider, a.purpose, a.necessity, a.category) == (
        "claude_cli",
        "code_review",
        "user_requested",
        "devops",
    )


async def test_cli_without_usage_records_unknowns(settings: Settings) -> None:
    store = MemoryUsageStore()
    cli = _cli(settings, _res(json.dumps({"verdict": "APPROVED", "summary": "x"})), store=None)
    cli.store = store  # the instance store works too
    await cli.run("prompt", "/bin/claude")
    settled = store.rows[1][2]
    assert settled is not None and settled.outcome == "ok"
    assert not settled.tokens_known and not settled.cost_known
    assert settled.cost_usd == 0 and settled.response_model is None


async def test_cli_timeout_and_failure_are_recorded_as_errors(settings: Settings) -> None:
    store = MemoryUsageStore()
    await _cli(settings, _res("", None, True)).run("p", "/bin/claude", store=store)
    await _cli(settings, _res(json.dumps({**ENVELOPE, "is_error": True,
                                           "subtype": "error_max_turns"}))).run(
        "p", "/bin/claude", store=store
    )  # fmt: skip
    await _cli(settings, _res("", 3)).run("p", "/bin/claude", store=store)
    s1, s2, s3 = (store.rows[i][2] for i in (1, 2, 3))
    assert s1 is not None and s1.error == "timeout" and not s1.tokens_known
    assert s2 is not None and s2.error == "cli_error_max_turns" and s2.tokens_known
    assert s3 is not None and s3.error == "exit_3" and not s3.cost_known


async def test_cli_that_cannot_start_made_no_model_call(settings: Settings) -> None:
    store = MemoryUsageStore()
    with pytest.raises(OSError):
        await _cli(settings, FileNotFoundError("claude")).run("p", "/bin/claude", store=store)
    assert store.rows == {}


async def test_cli_without_a_store_records_nothing(settings: Settings) -> None:
    res = await _cli(settings, _res(json.dumps(ENVELOPE))).run("p", "/bin/claude")
    assert res.ok


async def test_cli_store_failure_never_fails_the_run(settings: Settings) -> None:
    class Broken(MemoryUsageStore):
        async def record(self, **kw: Any) -> int:
            raise RuntimeError("db down")

    res = await _cli(settings, _res(json.dumps(ENVELOPE))).run("p", "/bin/x", store=Broken())
    assert res.ok


async def test_cli_run_through_a_real_subprocess(settings: Settings, tmp_path: Path) -> None:
    script = tmp_path / "claude"
    script.write_text(f"#!/bin/sh\ncat >/dev/null\necho '{json.dumps(ENVELOPE)}'\n")
    script.chmod(0o755)
    store = MemoryUsageStore()
    cli = ClaudeCLI(settings.model_copy(update={"CLAUDE_CLI_ARGS": ["-p"]}))
    res = await cli.run("PROMPT", str(script), limit_s=20, store=store)
    assert res.ok
    settled = store.rows[1][2]
    assert settled is not None and settled.output_tokens == 305 and settled.cost_known


# --- every call site declares its purpose ----------------------------------------------------


class Captured(Exception):
    pass


class SpyGateway:
    """Records the attribution a call would be written with, then stops the caller."""

    configured = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.seen: list[tuple[str, str, str]] = []

    async def call(self, **_kw: Any) -> Any:
        a = attribution()
        self.seen.append((a.purpose, a.necessity, a.category))
        raise Captured

    async def stream(self, **kw: Any) -> Any:
        return await self.call(**kw)


HUMAN = ("human_reasoning", "user_requested", "chat")


async def test_chat_router_assist_and_voice_are_human_reasoning(settings: Settings) -> None:
    spy = SpyGateway(settings.model_copy(update={"AI_MODEL_ROUTER": "claude-haiku-5-5"}))
    with pytest.raises(Captured):
        await chat.route(spy, "hello", None)  # type: ignore[arg-type]
    with pytest.raises(Captured):
        await assist._ask(spy, "claude-haiku-5-5", "sys", "user", 100)  # type: ignore[arg-type]
    with pytest.raises(Captured):
        async for _ in ClaudeVoiceClient(spy).chat_stream(  # type: ignore[arg-type]
            "claude-haiku-5-5", [{"role": "user", "content": "open trading"}], {}
        ):
            pass
    assert spy.seen == [HUMAN, HUMAN, HUMAN]


async def test_chat_turn_and_report_turn(settings: Settings, monkeypatch: Any) -> None:
    seen: list[tuple[str, str, str]] = []

    async def fake_run(*_a: Any, **_k: Any) -> Any:
        a = attribution()
        seen.append((a.purpose, a.necessity, a.category))
        raise Captured

    monkeypatch.setattr(loop, "run", fake_run)

    class Ctx:
        def __init__(self) -> None:
            self.settings = settings
            self.redactor = Redactor()
            self.user_id = None

    conv: Any = type("C", (), {"id": uuid.uuid4()})()
    for agent in ("general", "report"):
        with pytest.raises(Captured):
            await chat.turn(
                SpyGateway(settings),  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                Ctx(),  # type: ignore[arg-type]
                conversation=conv,
                history=[],
                prompt="hi",
                agent=agent,
            )
    assert seen == [HUMAN, ("other", "required", "other")]


async def test_chat_text_turn_is_human_reasoning(settings: Settings) -> None:
    spy = SpyGateway(settings)
    conv: Any = type("C", (), {"id": uuid.uuid4()})()
    with pytest.raises(Captured):
        await chat.text_turn(
            spy,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            settings,
            conversation=conv,
            history=[],
            prompt="hi",
            model="gpt-test",
        )
    assert spy.seen == [HUMAN]


async def test_research_explanation_is_optional_research_review(
    settings: Settings, monkeypatch: Any
) -> None:
    from app.agents.research import ai as research_ai

    async def fake_context(*_a: Any) -> dict[str, Any]:
        return {"x": 1}

    class Maker:
        def __call__(self) -> Any:
            return self

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(research_ai, "_context", fake_context)
    spy = SpyGateway(settings)
    with pytest.raises(Captured):
        await research_ai.explain(Maker(), spy, "signal", uuid.uuid4())  # type: ignore[arg-type]
    assert spy.seen == [("research_review", "optional", "research")]


async def test_music_rerank_is_optional_other(settings: Settings, monkeypatch: Any) -> None:
    from app.music import recommend

    monkeypatch.setattr(recommend, "_ai_prompt", lambda *_a: "prompt")
    spy = SpyGateway(settings)
    with pytest.raises(Captured):
        await recommend._ai_rerank(settings, spy, None, [object(), object()])  # type: ignore[arg-type,list-item]
    assert spy.seen == [("other", "optional", "other")]


async def test_kratos_route_is_category_kratos(settings: Settings) -> None:
    from tests.test_kratos_ai import _app, _post

    fake = FakeClaude([text_reply('{"summary": "ok"}')])
    app, store = _app(settings, fake)
    r = await _post(app)
    assert r.status_code == 200, r.text
    (rid,) = store.meta
    a = _attr(store, rid)
    assert (a.purpose, a.necessity, a.category) == ("research_review", "required", "kratos")


async def test_claude_review_declares_code_review(settings: Settings, monkeypatch: Any) -> None:
    from app.services import claude_review
    from app.services.review_filter import Classification, Filtered

    async def fake_diff(*_a: Any) -> tuple[bytes, bool]:
        return b"diff", False

    def fake_classify(title: str, body: str, diff: str, **_k: Any) -> Any:
        return Filtered(Classification("ALLOW"), title, body, diff)

    monkeypatch.setattr(claude_review, "fetch_diff", fake_diff)
    monkeypatch.setattr(claude_review, "classify", fake_classify)
    s = settings.model_copy(update={"CLAUDE_REVIEW_ENABLED": True})
    cli = _cli(s, _res(json.dumps(ENVELOPE)))

    async def avail(*_a: Any, **_k: Any) -> Any:
        from app.integrations.claude_cli import Availability

        return Availability(True, None, "1.0", "/bin/claude", 0.0)

    monkeypatch.setattr(cli, "availability", avail)
    job: Any = type("J", (), {"repo": "o/r", "base_sha": "a", "head_sha": "b", "title": "t",
                              "body": "b"})()  # fmt: skip
    store = MemoryUsageStore()
    out = await claude_review.review(job, s, None, cli, store=store)  # type: ignore[arg-type]
    assert out.verdict == "REVIEW_UNAVAILABLE"  # the envelope result is not a full review
    a = _attr(store, 1)
    assert (a.provider, a.purpose, a.necessity, a.category) == (
        "claude_cli",
        "code_review",
        "user_requested",
        "devops",
    )


# --- forbid_model_calls --------------------------------------------------------------------


async def test_forbid_model_calls_catches_every_path(settings: Settings, tmp_path: Path) -> None:
    gw = ClaudeGateway(_s(settings), MemoryUsageStore(), client=FakeClaude([text_reply("x")]))
    prov = _openai(_prov_settings(settings), Script(httpx.Response(200, content=OPENAI_STREAM)))
    sdk = anthropic.AsyncAnthropic(api_key=KEY, max_retries=0)
    sync_sdk = anthropic.Anthropic(api_key=KEY, max_retries=0)
    cli = _cli(settings, _res(json.dumps(ENVELOPE)))
    with forbid_model_calls() as guard:
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            await _call(gw)
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            await _stream(prov)
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            await sdk.messages.create(model="m", max_tokens=1, messages=[])
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            sdk.messages.stream(model="m", max_tokens=1, messages=[])
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            sync_sdk.messages.create(model="m", max_tokens=1, messages=[])
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            sync_sdk.messages.stream(model="m", max_tokens=1, messages=[])
        with pytest.raises(AssertionError, match=FORBIDDEN_MESSAGE):
            await cli.run("p", "/bin/claude")
        # A caller that swallows the error is still counted.
        try:
            await _call(gw)
        except Exception:
            pass
        assert guard.count == 8
        with pytest.raises(AssertionError):
            guard.assert_none()
    assert guard.attempts[:7] == [
        "claude_gateway.call",
        "http_provider.stream",
        "anthropic.AsyncMessages.create",
        "anthropic.AsyncMessages.stream",
        "anthropic.Messages.create",
        "anthropic.Messages.stream",
        "claude_cli.run",
    ]
    # Restored on exit: the gateway answers again.
    res = await _call(gw)
    assert res.text == "x"
    await sdk.close()
    sync_sdk.close()


async def test_forbid_model_calls_quiet_when_python_only() -> None:
    with forbid_model_calls() as guard:
        assert sum(range(10)) == 45
    guard.assert_none()
    assert guard.count == 0


def test_settlement_defaults_are_known() -> None:
    s = Settlement(outcome="ok")
    assert s.tokens_known and s.cost_known and s.response_model is None


async def test_memory_store_leaves_cli_cost_out_of_budgets() -> None:
    from decimal import Decimal

    from app.ai.budget import MemoryUsageStore, Settlement

    store = MemoryUsageStore()
    await store.record(
        agent="claude_review",
        budget="reserve",
        model="cli-default",
        provider="claude_cli",
        settlement=Settlement(outcome="ok", cost_usd=Decimal("1.5")),
    )
    spend = await store.spend()
    assert spend.total == 0 and spend.by_budget.get("reserve", Decimal(0)) == 0
