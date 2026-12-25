"""The Learning mentor against the test database (docs/51-learning.md). Claude is a scripted
fake: no network, no key. Gates (and that the fake saw nothing while gated), streaming, the
learner's measured context in the prompt, accounting rows, budget, status."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from pydantic import SecretStr

from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway
from app.learning.settings import LearningSettings, set_learning_settings
from tests.fake_claude import FakeClaude, text_reply
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
L = "/api/v1/learning"
KEY = "sk-ant-api03-" + "l" * 40


@pytest.fixture(autouse=True)
def _reset() -> Any:
    set_learning_settings(None)
    yield
    set_learning_settings(None)


def _install(
    env: Env, replies: list[Any], *, enabled: bool = True, budget: str = "5"
) -> FakeClaude:
    fake = FakeClaude(replies)
    s = env.app.state.settings.model_copy(
        update={"ANTHROPIC_API_KEY": SecretStr(KEY), "AI_MODEL_FAST": "claude-haiku-5-5"}
    )
    env.app.state.settings = s
    env.app.state.ai = ClaudeGateway(s, PgUsageStore(env.maker), client=fake)
    set_learning_settings(
        LearningSettings(LEARNING_AI_ENABLED=enabled, LEARNING_AI_BUDGET_USD=Decimal(budget))
    )
    return fake


def _events(text: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in text.split("\n\n"):
        lines = dict(
            line.split(": ", 1)
            for line in block.splitlines()
            if ": " in line and not line.startswith(":")
        )
        if "event" in lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


BODY = {
    "message": "Why does map return a new array?",
    "context": {
        "concept": "javascript.arrays.map",
        "code": "const b = a.map(x => x * 2)",
        "language": "javascript",
        "parts": ["array-in", "array-out"],
    },
}


async def test_gates_before_any_model_call(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(env, [], enabled=False)
        r = await env.send("a", "POST", f"{L}/mentor", json={**BODY, "mode": "exam"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "exam_mode"
        r = await env.send("a", "POST", f"{L}/mentor", json=BODY)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "learning_ai_disabled"
        fake = _install(env, [])
        r = await env.send("a", "POST", f"{L}/mentor", json=BODY)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "consent_required"
        assert fake.calls == []
        st = (await env.get("a", f"{L}/ai/status")).json()
        assert (
            st["enabled_globally"]
            and not st["allowed"]
            and st["model"] == "claude-haiku-5-5"
            and st["budget"]["limit_usd"] == 5
        )


async def test_streams_records_and_uses_measured_context(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(
            env,
            [
                text_reply(
                    "map returns a new array; look at [[part:array-out]] and [[line:1]].",
                    input_tokens=321,
                    output_tokens=45,
                )
            ],
        )
        await env.send(
            "a", "PUT", f"{L}/preferences", json={"ai_enabled": True, "mentor_language": "te"}
        )
        fail = {
            "client_id": "mx-000001",
            "concept": "javascript.arrays.map",
            "pack_version": "1.0",
            "item_id": "b1",
            "activity": "fix_bug",
            "outcome": "fail",
            "score": 0,
            "verified_by": "tests",
            "detail": {"mistake": "mutated the input"},
        }
        assert (await env.send("a", "POST", f"{L}/evidence", json=fail)).status_code == 201
        r = await env.send(
            "a",
            "POST",
            f"{L}/mentor",
            json={
                **BODY,
                "language": "te",
                "voice": True,
                "history": [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"}],
            },
        )
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        ev = _events(r.text)
        kinds = [k for k, _ in ev]
        assert kinds[0] == "start" and "text" in kinds and kinds[-1] == "done", kinds
        assert ev[0][1] == {
            "provider": "anthropic",
            "model": "claude-haiku-5-5",
            "reason": "You asked the mentor to explain by voice",
        }
        assert "".join(d["delta"] for k, d in ev if k == "text").startswith(
            "map returns a new array"
        )
        done = ev[-1][1]
        assert done["markers"] == [["part", "array-out"], ["line", "1"]]
        inv = done["invocation"]
        assert (
            inv["input_tokens"],
            inv["output_tokens"],
            inv["outcome"],
            inv["purpose"],
            inv["mode"],
        ) == (321, 45, "ok", "mentor", "mentor")
        assert inv["cost_usd"] is not None and inv["concept"] == "javascript.arrays.map"
        sent = fake.calls[0]
        system = sent["system"][0]["text"]
        assert (
            "Telugu" in system
            and "fix bug fail (mutated the input)" in system
            and "array-in, array-out" in system
        )
        assert sent["model"] == "claude-haiku-5-5" and sent["max_tokens"] <= 900
        assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
        assert "<workspace>" in sent["messages"][-1]["content"]
        page = (await env.get("a", f"{L}/ai/invocations")).json()
        assert page["total"] == 1 and page["items"][0]["reason"].endswith("by voice")
        assert (await env.get("b", f"{L}/ai/invocations")).json()["total"] == 0
        x = (await env.get("a", f"{L}/export")).json()
        assert len(x["ai_invocations"]) == 1


async def test_practice_hint_and_budget(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(env, [text_reply("Look at what map returns.")], budget="0")
        await env.send("a", "PUT", f"{L}/preferences", json={"ai_enabled": True})
        r = await env.send(
            "a", "POST", f"{L}/mentor", json={**BODY, "mode": "practice", "hint_level": 2}
        )
        ev = _events(r.text)
        assert ev[-1][0] == "error" and ev[-1][1]["code"] == "budget_exceeded"
        assert fake.calls == []
        rows = (await env.get("a", f"{L}/ai/invocations")).json()["items"]
        assert rows[0]["outcome"] == "budget" and rows[0]["purpose"] == "hint"
        _install(env, [text_reply("Look at what map returns.")], budget="5")
        r = await env.send(
            "a", "POST", f"{L}/mentor", json={**BODY, "mode": "practice", "hint_level": 2}
        )
        assert _events(r.text)[-1][0] == "done"
