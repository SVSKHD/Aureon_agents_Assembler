"""Python-only enforcement at every model entry point (PHASE_3_CONTRACTS.md section 5).

Inside `python_only_scope` the first statement of ClaudeGateway.call, HttpTextProvider.stream,
the Anthropic SDK message endpoints and ClaudeCLI.run raises PythonOnlyViolation: before any
budget reservation, request, subprocess or usage row. Indirect paths (a capability that
calls the gateway, asyncio tasks and asyncio.to_thread) inherit the scope. Outside the scope
nothing changes (the existing gateway/provider/budget suites cover the normal behaviour).
No network, no subprocess, no AI."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import pytest
from anthropic.resources.messages import Messages
from pydantic import SecretStr

from app.ai import python_only
from app.ai.budget import MemoryUsageStore
from app.ai.gateway import _PYTHON_ONLY_GUARD, ClaudeGateway, sdk_message_endpoints
from app.ai.providers.openai import OpenAIProvider
from app.ai.python_only import PythonOnlyViolation, python_only_scope
from app.core.config import Settings
from app.integrations.claude_cli import ClaudeCLI, CLIResult
from tests.fake_claude import FakeClaude, text_reply

KEY = "sk-ant-api03-" + "k" * 40
ARGS: dict[str, Any] = {
    "agent": "general",
    "budget": "chat",
    "system": "You are a test.",
    "messages": [{"role": "user", "content": "hello"}],
}


@pytest.fixture
def violations() -> Any:
    seen: list[tuple[Any, str]] = []

    def listener(scope: Any, entry: str) -> None:
        seen.append((scope, entry))

    python_only.on_violation(listener)
    yield seen
    python_only._listeners.remove(listener)


def _gateway(settings: Settings) -> tuple[ClaudeGateway, FakeClaude, MemoryUsageStore]:
    s = settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
    fake = FakeClaude([text_reply("hi")])
    store = MemoryUsageStore()
    return ClaudeGateway(s, store, client=fake), fake, store


# --- ClaudeGateway.call -----------------------------------------------------------------------


async def test_gateway_refuses_inside_the_scope(settings: Settings, violations: Any) -> None:
    gw, fake, store = _gateway(settings)
    with python_only_scope(run_id="r1", step_id="s1", plugin_ref="x@1.0.0"):
        with pytest.raises(PythonOnlyViolation) as e:
            await gw.call(**ARGS)
    assert e.value.entrypoint == "claude_gateway.call"
    assert fake.calls == []  # nothing was sent
    assert store.rows == {}  # nothing was reserved
    assert violations and violations[0][0].plugin_ref == "x@1.0.0"
    # outside the scope: unchanged
    res = await gw.call(**ARGS)
    assert res.text == "hi" and len(fake.calls) == 1


async def test_a_capability_calling_the_gateway_is_refused(settings: Settings) -> None:
    gw, fake, _ = _gateway(settings)

    async def summarise_capability(text: str) -> str:  # e.g. a tool helper deep in a plugin
        return (await gw.call(**{**ARGS, "messages": [{"role": "user", "content": text}]})).text

    async def plugin_step() -> str:
        return await summarise_capability("x")

    with python_only_scope(plugin_ref="p@1.0.0"):
        with pytest.raises(PythonOnlyViolation):
            await plugin_step()
        # a task started inside the scope inherits it
        with pytest.raises(PythonOnlyViolation):
            await asyncio.create_task(plugin_step())
    assert fake.calls == []


async def test_to_thread_inherits_the_scope(settings: Settings) -> None:
    gw, fake, _ = _gateway(settings)

    def blocking_helper() -> Any:  # sync code run in a worker thread, with its own loop
        return asyncio.run(gw.call(**ARGS))

    with python_only_scope(plugin_ref="p@1.0.0"):
        with pytest.raises(PythonOnlyViolation):
            await asyncio.to_thread(blocking_helper)
        with pytest.raises(PythonOnlyViolation):
            await asyncio.to_thread(python_only.check_model_call_allowed, "custom")
    assert fake.calls == []
    assert (await asyncio.to_thread(blocking_helper)).text == "hi"


# --- the Anthropic SDK endpoints --------------------------------------------------------------


def test_every_sdk_message_endpoint_is_guarded() -> None:
    endpoints = sdk_message_endpoints()
    assert {(o.__name__, a) for o, a in endpoints} >= {
        ("Messages", "create"), ("Messages", "stream"),
        ("AsyncMessages", "create"), ("AsyncMessages", "stream"),
    }  # fmt: skip
    for owner, attr in endpoints:
        assert getattr(owner.__dict__[attr], _PYTHON_ONLY_GUARD, False), (owner, attr)
    # the wrapper keeps the original's calling convention
    for owner, attr in endpoints:
        fn = owner.__dict__[attr]
        assert inspect.iscoroutinefunction(fn) == inspect.iscoroutinefunction(fn.__wrapped__)


async def test_sdk_endpoints_refuse_before_any_request() -> None:
    sent: list[httpx2.Request] = []

    def transport(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(500)

    aclient = anthropic.AsyncAnthropic(
        api_key=KEY, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(transport)),
        max_retries=0,
    )  # fmt: skip
    client = anthropic.Anthropic(
        api_key=KEY, http_client=httpx2.Client(transport=httpx2.MockTransport(transport)),
        max_retries=0,
    )  # fmt: skip
    body: dict[str, Any] = {"model": "claude-x", "max_tokens": 1, "messages": ARGS["messages"]}
    with python_only_scope():
        with pytest.raises(PythonOnlyViolation) as e1:
            await aclient.messages.create(**body)
        with pytest.raises(PythonOnlyViolation) as e2:
            aclient.messages.stream(**body)
        with pytest.raises(PythonOnlyViolation) as e3:
            client.messages.create(**body)
        with pytest.raises(PythonOnlyViolation):
            client.messages.stream(**body)
    assert e1.value.entrypoint == "anthropic.AsyncMessages.create"
    assert e2.value.entrypoint == "anthropic.AsyncMessages.stream"
    assert e3.value.entrypoint == "anthropic.Messages.create"
    assert sent == []
    assert Messages.create.__wrapped__  # functools.wraps kept the original reachable
    await aclient.close()
    client.close()


# --- HttpTextProvider.stream (OpenAI, Gemini) -------------------------------------------------


async def test_http_provider_refuses_inside_the_scope(settings: Settings) -> None:
    sent: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    s = settings.model_copy(update={"OPENAI_API_KEY": SecretStr("sk-" + "o" * 40)})
    store = MemoryUsageStore()
    p = OpenAIProvider(s, store, transport=httpx.MockTransport(transport))
    with python_only_scope(), pytest.raises(PythonOnlyViolation) as e:
        await p.stream(**ARGS, model="gpt-x")
    assert e.value.entrypoint == "http_provider.stream" and sent == []
    # outside: the provider's own checks run as before (unconfigured provider)
    bare = OpenAIProvider(settings.model_copy(update={"OPENAI_API_KEY": None}), store)
    with pytest.raises(Exception) as other:
        await bare.stream(**ARGS, model="gpt-x")
    assert not isinstance(other.value, PythonOnlyViolation)


# --- ClaudeCLI.run ----------------------------------------------------------------------------


async def test_claude_cli_refuses_before_starting_a_process(settings: Settings) -> None:
    started: list[Sequence[str]] = []

    async def runner(
        argv: Sequence[str], stdin: bytes | None, limit: float, env: Mapping[str, str], cwd: Path
    ) -> CLIResult:
        started.append(argv)
        return CLIResult(exit_code=0, stdout="{}", stderr="", duration_ms=1, timed_out=False)

    cli = ClaudeCLI(settings, runner=runner)
    with python_only_scope(), pytest.raises(PythonOnlyViolation) as e:
        await cli.run("prompt", "/usr/bin/claude")
    assert e.value.entrypoint == "claude_cli.run" and started == []
    await cli.run("prompt", "/usr/bin/claude")  # outside: runs
    assert len(started) == 1


def test_scope_is_not_leaked() -> None:
    assert python_only.current_scope() is None
    with python_only_scope(plugin_ref="a@1.0.0"):
        assert python_only.current_scope() is not None
    assert python_only.current_scope() is None
    python_only.check_model_call_allowed("outside")  # no exception
