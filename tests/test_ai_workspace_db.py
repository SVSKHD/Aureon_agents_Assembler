"""The AI workspace API against the test database (docs/48-ai-workspace-api.md): providers,
chat with a provider / model / tools / turn_id, cancel, conversations (search, archive,
rename, delete, fork), correction and extraction, artifacts. Claude is a scripted fake;
Gemini and OpenAI answer through httpx.MockTransport. No network, no key."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from anthropic.types import Message as ClaudeMessage
from pydantic import SecretStr
from sqlalchemy import func, select

from app.ai import providers as ai_providers
from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway
from app.ai.providers.gemini import GeminiProvider
from app.ai.providers.openai import OpenAIProvider
from app.ai.turns import TURNS
from app.models.ai import Conversation, Message, Usage
from tests.fake_claude import FakeClaude, text_reply, tool_reply
from tests.test_agents import Env, EnvFactory, make_env  # noqa: F401
from tests.test_ai_db import _events

pytestmark = pytest.mark.db

KEY = "sk-ant-api03-" + "w" * 40
G_KEY = "AIza" + "w" * 35
O_KEY = "sk-proj-" + "w" * 40
PRICES = {
    "gemini-test-pro": {"input": "1", "output": "10"},
    "gpt-test": {"input": "2", "output": "8"},
}


def _gemini_sse(text: str) -> bytes:
    events = [
        {
            "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
        },
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


class Wire:
    """Gemini + OpenAI endpoints: model lists and scripted answers; records requests."""

    def __init__(self) -> None:
        self.answers: list[bytes] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET" and request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-test-pro",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                },
            )
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "gpt-test"}, {"id": "gpt-free"}]})
        return httpx.Response(200, content=self.answers.pop(0))


def _install(env: Env, replies: list[Any], **settings: Any) -> tuple[FakeClaude, Wire]:
    fake = FakeClaude(replies)
    s = env.app.state.settings.model_copy(
        update={
            "ANTHROPIC_API_KEY": SecretStr(KEY),
            "GEMINI_API_KEY": SecretStr(G_KEY),
            "OPENAI_API_KEY": SecretStr(O_KEY),
            "AI_MODEL_PRICES": {
                k: {kk: Decimal(vv) for kk, vv in v.items()} for k, v in PRICES.items()
            },
            **settings,
        }
    )
    env.app.state.settings = s
    env.app.state.ai = ClaudeGateway(s, PgUsageStore(env.maker), client=fake)
    wire = Wire()
    transport = httpx.MockTransport(wire)
    env.app.state.ai_providers = {
        "google": GeminiProvider(s, PgUsageStore(env.maker), transport=transport),
        "openai": OpenAIProvider(s, PgUsageStore(env.maker), transport=transport),
    }
    return fake, wire


async def _chat(env: Env, who: str = "admin", **body: Any) -> tuple[Any, list[Any]]:
    body.setdefault("agent", "general")
    r = await env.post(who, "/api/ai/chat", json=body)
    return r, _events(r.text) if r.status_code == 200 else []


# --- providers ---------------------------------------------------------------------------


async def test_providers_lists_priced_models_and_needs_a_session(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        _install(env, [])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app), base_url="https://test"
        ) as c:
            assert (await c.get("/api/ai/providers")).status_code == 401
        body = (await env.user.get("/api/ai/providers")).json()
        by = {p["id"]: p for p in body["providers"]}
        assert [m["id"] for m in by["google"]["models"]] == ["gemini-test-pro"]
        assert [m["id"] for m in by["openai"]["models"]] == ["gpt-test"]  # gpt-free: no price
        assert by["anthropic"]["models"][0]["id"] == "claude-haiku-5-5"
        assert all(p["configured"] for p in body["providers"])
        assert KEY not in json.dumps(body) and G_KEY not in json.dumps(body)


# --- chat ---------------------------------------------------------------------------------


async def test_gemini_conversation_streams_saves_and_keeps_its_provider(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        fake, wire = _install(env, [])
        wire.answers = [_gemini_sse("Bonjour."), _gemini_sse("Encore.")]
        r, ev = await _chat(
            env, message="Customer: Ravi Kumar says hi", provider="google", model="gemini-test-pro"
        )
        assert r.status_code == 200, r.text
        kinds = [k for k, _ in ev]
        assert kinds[0] == "meta" and kinds[-1] == "done", ev
        meta, done = ev[0][1], ev[-1][1]
        assert (meta["provider"], meta["model"]) == ("google", "gemini-test-pro")
        uuid.UUID(meta["turn_id"])
        assert done["text"] == "Bonjour." and done["provider"] == "google"
        assert (done["input_tokens"], done["output_tokens"]) == (50, 10)
        assert Decimal(done["cost_usd"]) > 0 and done["latency_ms"] >= 0
        assert fake.calls == []  # Claude neither routed nor answered
        sent = json.loads(wire.requests[-1].content)
        assert "Ravi Kumar" not in json.dumps(sent) and "[NAME]" in json.dumps(sent)
        conv = done["conversation_id"]

        # Continuing: no provider needed; another provider is refused; history is plain text.
        _, ev2 = await _chat(env, conversation_id=conv, message="again")
        assert ev2[-1][0] == "done", ev2
        contents = json.loads(wire.requests[-1].content)["contents"]
        assert [c["role"] for c in contents] == ["user", "model", "user"]
        assert contents[1]["parts"][0]["text"] == "Bonjour."
        bad = await env.post(
            "admin",
            "/api/ai/chat",
            json={"conversation_id": conv, "message": "x", "provider": "openai"},
        )
        assert bad.status_code == 409 and bad.json()["detail"]["code"] == "provider_mismatch"

        detail = (await env.admin.get(f"/api/ai/conversations/{conv}")).json()
        assert detail["provider"] == "google" and detail["model"] == "gemini-test-pro"
        assert [(m["role"], m["provider"], m["status"]) for m in detail["messages"]] == [
            ("user", None, "complete"),
            ("assistant", "google", "complete"),
            ("user", None, "complete"),
            ("assistant", "google", "complete"),
        ]
        rows = await env.scalar(
            select(func.count()).select_from(Usage).where(Usage.model == "gemini-test-pro")
        )
        assert rows == 2


async def test_chat_validates_provider_model_attachments_and_turn_ids(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        _install(env, [text_reply("ok")])
        r, _ = await _chat(env, message="hi", provider="openai")
        assert r.status_code == 422 and r.json()["detail"]["code"] == "model_not_available"
        r, _ = await _chat(env, message="hi", provider="openai", model="gpt-free")  # unpriced
        assert r.status_code == 422 and r.json()["detail"]["code"] == "model_not_available"
        r, _ = await _chat(env, message="hi", model="claude-unknown-1")
        assert r.status_code == 422
        r, _ = await _chat(
            env,
            message="hi",
            provider="google",
            model="gemini-test-pro",
            attachments=[str(uuid.uuid4())],
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "attachments_not_supported"
        r, _ = await _chat(env, message="hi", provider="mistral")
        assert r.status_code == 422
        turn = str(uuid.uuid4())
        r, ev = await _chat(env, message="hi", turn_id=turn)
        assert ev[0][1]["turn_id"] == turn and ev[-1][0] == "done"
        r, _ = await _chat(env, message="hi", turn_id=turn)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate_turn"
        # No key for a provider: shown as not configured, never simulated.
        env.app.state.ai_providers = {
            k: type(v)(env.settings, PgUsageStore(env.maker))
            for k, v in env.app.state.ai_providers.items()
        }
        r, _ = await _chat(env, message="hi", provider="google", model="gemini-test-pro")
        assert r.status_code == 503
        assert r.json()["detail"] == {
            "code": "provider_not_configured",
            "message": "GEMINI_API_KEY is not set",
        }


async def test_tools_none_offers_no_tools_and_skips_the_router(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        fake, _ = _install(env, [text_reply("plain")])
        r, ev = (
            await env.post(
                "user", "/api/ai/chat", json={"message": "compare this", "tools": "none"}
            ),
            None,
        )
        ev = _events(r.text)
        assert ev[-1][0] == "done" and ev[-1][1]["text"] == "plain"
        assert len(fake.calls) == 1  # no router call
        assert "tools" not in fake.calls[0]
        assert "no tools" in fake.calls[0]["system"][0]["text"]


async def test_a_chosen_claude_model_sticks_to_the_conversation(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        fake, _ = _install(env, [text_reply("a"), text_reply("b")])
        _, ev = await _chat(env, message="hi", model="claude-haiku-5-5")
        conv = ev[-1][1]["conversation_id"]
        assert ev[-1][1]["model"] == "claude-haiku-5-5"
        await _chat(env, conversation_id=conv, message="more")
        assert [c["model"] for c in fake.calls] == ["claude-haiku-5-5", "claude-haiku-5-5"]
        row = await env.scalar(
            select(Message).where(Message.role == "assistant").order_by(Message.id.desc())
        )
        assert row is not None and row.model == "claude-haiku-5-5"
        assert row.prompt_tokens and row.completion_tokens


class _SlowStream:
    def __init__(self, gate: asyncio.Event) -> None:
        self.gate = gate

    async def __aenter__(self) -> _SlowStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    @property
    def text_stream(self) -> AsyncIterator[str]:
        async def gen() -> AsyncIterator[str]:
            yield "Partial answer"
            self.gate.set()
            await asyncio.sleep(60)
            yield "never"

        return gen()

    async def get_final_message(self) -> ClaudeMessage:  # pragma: no cover - never reached
        raise AssertionError


async def test_cancel_saves_the_partial_answer_and_settles(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        fake, _ = _install(env, [text_reply("after")])
        gate = asyncio.Event()
        original = fake.messages.stream

        def slow(**params: Any) -> _SlowStream:
            fake.calls.append(params)
            return _SlowStream(gate)

        fake.messages.stream = slow  # type: ignore[method-assign]
        turn = str(uuid.uuid4())
        task = asyncio.create_task(_chat(env, "user", message="long question", turn_id=turn))
        await asyncio.wait_for(gate.wait(), 10)
        # Someone else cannot stop it, an unknown id is 404, no CSRF is 403.
        other = await env.post("admin", f"/api/ai/chat/{turn}/cancel")
        assert other.status_code == 404
        assert (await env.user.post(f"/api/ai/chat/{turn}/cancel")).status_code == 403
        r = await env.post("user", f"/api/ai/chat/{turn}/cancel")
        assert r.status_code == 202 and r.json() == {"cancelled": True}
        _, ev = await asyncio.wait_for(task, 10)
        kinds = [k for k, _ in ev]
        assert kinds[-1] == "cancelled" and "done" not in kinds, ev
        data = ev[-1][1]
        assert data["text"] == "Partial answer"
        again = await env.post("user", f"/api/ai/chat/{turn}/cancel")
        assert again.status_code == 202 and again.json() == {"cancelled": False}
        assert uuid.UUID(turn) not in TURNS._running

        detail = (await env.user.get(f"/api/ai/conversations/{data['conversation_id']}")).json()
        last = detail["messages"][-1]
        assert (last["id"], last["status"], last["content"]) == (
            data["message_id"],
            "cancelled",
            "Partial answer",
        )
        usage = await env.scalar(select(Usage).where(Usage.error == "cancelled"))
        assert usage is not None and usage.cost_usd > 0  # the reserved worst case

        # The conversation continues: the partial answer replays as plain text.
        fake.messages.stream = original  # type: ignore[method-assign]
        _, ev2 = await _chat(env, "user", conversation_id=data["conversation_id"], message="go on")
        assert ev2[-1][0] == "done", ev2
        sent = fake.calls[-1]["messages"]
        assert [m["role"] for m in sent] == ["user", "assistant", "user"]
        assert sent[1]["content"] == [{"type": "text", "text": "Partial answer"}]


async def test_cancel_unknown_turn_is_404(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        r = await env.post("user", f"/api/ai/chat/{uuid.uuid4()}/cancel")
        assert r.status_code == 404 and r.json()["detail"]["code"] == "turn_not_found"


async def test_tool_events_reach_the_client(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        _install(env, [tool_reply([("get_portfolio_summary", {})]), text_reply("done")])
        _, ev = await _chat(env, message="how am I doing?", agent="investments")
        tools = [d for k, d in ev if k == "tool"]
        assert [t["status"] for t in tools] == ["running", "ok"]


async def test_old_conversations_continue_on_claude(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake, _ = _install(env, [text_reply("still here")])
        async with env.maker() as db, db.begin():
            uid = (await env.user.get("/api/auth/me")).json()["id"]
            conv = Conversation(
                user_id=uuid.UUID(uid), title="old", model="llama3.1", provider="ollama"
            )
            db.add(conv)
            await db.flush()
            db.add(Message(conversation_id=conv.id, role="user", content="hello"))
            db.add(Message(conversation_id=conv.id, role="assistant", content="hi there"))
            cid = conv.id
        _, ev = await _chat(env, "user", conversation_id=str(cid), message="and now")
        assert ev[-1][0] == "done" and ev[-1][1]["provider"] == "anthropic"
        assert fake.calls[-1]["model"] == "claude-opus-5-5"  # not the old Ollama model
        listing = (await env.user.get("/api/ai/conversations")).json()
        assert listing["items"][0]["provider"] == "anthropic"
        assert ai_providers.effective_provider("gemini") == "anthropic"


# --- conversations ------------------------------------------------------------------------


async def test_search_archive_rename_and_delete(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        _install(env, [text_reply("Gold is up."), text_reply("Fine."), text_reply("Other.")])
        _, a = await _chat(env, "user", message="XAUUSD outlook")
        _, b = await _chat(env, "user", message="weather today")
        _, c = await _chat(env, "admin", message="XAUUSD for admin")
        ca, cb = a[-1][1]["conversation_id"], b[-1][1]["conversation_id"]
        cc = c[-1][1]["conversation_id"]

        def ids(r: Any) -> list[str]:
            return [i["id"] for i in r.json()["items"]]

        assert ids(await env.user.get("/api/ai/conversations?q=xauusd")) == [ca]  # title
        assert ids(await env.user.get("/api/ai/conversations?q=gold IS")) == [ca]  # answer text
        assert ids(await env.user.get("/api/ai/conversations?q=100%25")) == []  # % is literal
        item = (await env.user.get("/api/ai/conversations")).json()["items"][0]
        assert item["message_count"] == 2 and item["provider"] == "anthropic"
        assert item["archived_at"] is None and item["forked_from"] is None

        url = f"/api/ai/conversations/{ca}"
        assert (await env.user.patch(url, json={"archived": True})).status_code == 403  # CSRF
        r = await env.user.patch(
            url,
            json={"archived": True, "title": "  Gold   notes "},
            headers={"x-csrf-token": env.csrf["user"]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["title"] == "Gold notes" and r.json()["archived_at"] is not None
        assert ids(await env.user.get("/api/ai/conversations")) == [cb]
        assert ids(await env.user.get("/api/ai/conversations?archived=true")) == [ca]
        assert set(ids(await env.user.get("/api/ai/conversations?archived=all"))) == {ca, cb}
        h = {"x-csrf-token": env.csrf["user"]}
        bad = await env.user.patch(url, json={"model": "claude-nope"}, headers=h)
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "model_not_available"
        ok = await env.user.patch(
            url, json={"model": "claude-haiku-5-5", "archived": False}, headers=h
        )
        assert ok.json()["model"] == "claude-haiku-5-5" and ok.json()["archived_at"] is None
        assert (await env.user.patch(url, json={"title": ""}, headers=h)).status_code == 422
        assert (await env.user.patch(url, json={"color": "red"}, headers=h)).status_code == 422
        # Another user's conversation: 404 for every verb.
        other = f"/api/ai/conversations/{cc}"
        assert (await env.user.patch(other, json={"title": "x"}, headers=h)).status_code == 404
        assert (await env.user.delete(other, headers=h)).status_code == 404
        r = await env.post("user", f"{other}/fork", json={"message_id": 1, "include": "through"})
        assert r.status_code == 404

        assert (await env.user.delete(url)).status_code == 403  # CSRF
        assert (await env.user.delete(url, headers=h)).status_code == 204
        assert (await env.user.get(url)).status_code == 404
        left = select(func.count()).select_from(Message)
        assert await env.scalar(left.where(Message.conversation_id == uuid.UUID(ca))) == 0
        assert await env.scalar(select(func.count()).select_from(Usage)) == 3  # kept, unlinked


async def test_fork_before_and_through(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake, _ = _install(
            env,
            [
                tool_reply([("get_portfolio_summary", {})]),
                text_reply("First answer."),
                text_reply("Second answer."),
                text_reply("Regenerated."),
                text_reply("Branched."),
            ],
        )
        _, e1 = await _chat(env, message="first", agent="investments")
        conv = e1[-1][1]["conversation_id"]
        await _chat(env, conversation_id=conv, message="second")
        detail = (await env.admin.get(f"/api/ai/conversations/{conv}")).json()
        msgs = detail["messages"]
        assert [m["content"] for m in msgs] == [
            "first",
            "First answer.",
            "second",
            "Second answer.",
        ]
        url = f"/api/ai/conversations/{conv}/fork"

        # Regenerate: fork before the second question; the copy ends after the first answer.
        r = await env.post("admin", url, json={"message_id": msgs[2]["id"], "include": "before"})
        assert r.status_code == 201, r.text
        f1 = r.json()
        assert f1["forked_from"] == {"conversation_id": conv, "message_id": msgs[2]["id"]}
        assert f1["message_count"] == 2 and f1["id"] != conv and f1["provider"] == "anthropic"
        _, ev = await _chat(env, conversation_id=f1["id"], message="second")
        assert ev[-1][1]["text"] == "Regenerated."
        replayed = fake.calls[-1]["messages"]
        # The copied tool steps replay exactly: user, tool_use, tool_result, answer, new.
        assert [m["role"] for m in replayed] == ["user", "assistant", "user", "assistant", "user"]
        assert replayed[1]["content"][0]["type"] == "tool_use"

        # Before an answer: the copy ends on its question (tool steps dropped).
        r = await env.post("admin", url, json={"message_id": msgs[1]["id"], "include": "before"})
        assert r.json()["message_count"] == 1
        # Through a question, then continue: consecutive user turns are merged on replay.
        r = await env.post("admin", url, json={"message_id": msgs[2]["id"], "include": "through"})
        f3 = r.json()
        assert f3["message_count"] == 3
        _, ev = await _chat(env, conversation_id=f3["id"], message="and also this")
        assert ev[-1][1]["text"] == "Branched."
        last = fake.calls[-1]["messages"]
        assert [m["role"] for m in last][-2:] == ["assistant", "user"]
        assert len(last[-1]["content"]) == 2  # "second" + "and also this" in one user turn

        # The source is unchanged; bad points are refused.
        after = (await env.admin.get(f"/api/ai/conversations/{conv}")).json()
        assert [m["id"] for m in after["messages"]] == [m["id"] for m in msgs]
        bad = await env.post("admin", url, json={"message_id": 999999, "include": "before"})
        assert bad.status_code == 404 and bad.json()["detail"]["code"] == "message_not_found"
        bad = await env.post("admin", url, json={"message_id": msgs[0]["id"], "include": "x"})
        assert bad.status_code == 422
        assert (
            await env.admin.post(url, json={"message_id": 1, "include": "before"})
        ).status_code == 403
        listing = (await env.admin.get("/api/ai/conversations")).json()
        assert listing["total"] == 4


# --- correction and extraction ------------------------------------------------------------


async def test_correct_and_extract_routes(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        body = {"text": "helo wrld", "mode": "correct"}
        assert (await env.user.post("/api/ai/correct", json=body)).status_code == 403  # CSRF
        r = await env.post("user", "/api/ai/correct", json=body)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "ai_not_configured"
        extraction = {
            "tasks": [
                {"title": "Ship Astra", "date": "2026-12-23", "source_quote": "ship Astra tomorrow"}
            ],
            "notes": [],
            "questions": [],
        }
        fake, _ = _install(
            env,
            [
                text_reply(json.dumps({"text": "Hello world.", "notes": []})),
                text_reply(json.dumps(extraction)),
                text_reply("not json"),
            ],
        )
        r = await env.post("user", "/api/ai/correct", json=body)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["text"] == "Hello world." and out["mode"] == "correct"
        assert out["model"] == "claude-haiku-5-5" and Decimal(out["cost_usd"]) > 0
        r = await env.post(
            "user",
            "/api/ai/extract",
            json={
                "text": "ship Astra tomorrow",
                "source": "voice",
                "today": "2026-12-22",
                "projects": [{"id": "p1", "name": "Astra"}],
            },
        )
        assert r.status_code == 200, r.text
        task = r.json()["tasks"][0]
        assert task["date"] == "2026-12-23" and task["project_id"] is None
        r = await env.post("user", "/api/ai/correct", json=body)
        assert r.status_code == 502 and r.json()["detail"]["code"] == "invalid_model_output"
        usage = await env.scalar(
            select(func.count()).select_from(Usage).where(Usage.agent == "assist")
        )
        assert usage == 3
        # Validation: lengths, enums, translate needs a language, unknown fields, timezones.
        for bad in (
            {"text": "x" * 8001},
            {"text": "x", "mode": "poem"},
            {"text": "x", "mode": "translate"},
            {"text": "x", "vocabulary": ["y" * 81]},
            {"text": "x", "extra": 1},
        ):
            assert (await env.post("user", "/api/ai/correct", json=bad)).status_code == 422, bad
        for bad in (
            {"text": "x" * 20_001},
            {"text": "x", "source": "email"},
            {"text": "x", "timezone": "Mars/Base"},
            {"text": "x", "projects": [{"id": "p", "name": "n"}] * 101},
        ):
            assert (await env.post("user", "/api/ai/extract", json=bad)).status_code == 422, bad
        assert len(fake.calls) == 3


async def test_assist_is_rate_limited(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        _install(
            env,
            [text_reply(json.dumps({"text": "ok", "notes": []}))] * 3,
            AI_ASSIST_REQUESTS_PER_MINUTE=2,
        )
        codes = [
            (await env.post("user", "/api/ai/correct", json={"text": "a"})).status_code
            for _ in range(3)
        ]
        assert codes == [200, 200, 429]
        # The chat limit is a separate bucket.
        _, ev = await _chat(env, "user", message="hi")
        assert ev and ev[-1][0] == "done"


# --- artifacts ----------------------------------------------------------------------------


async def test_artifacts_versions_restore_and_ownership(make_env: EnvFactory) -> None:  # noqa: F811
    from app.api.v1 import ai_artifacts

    async with make_env() as env:
        _install(env, [text_reply("Here is code.")])
        _, ev = await _chat(env, "user", message="write code")
        conv, mid = ev[-1][1]["conversation_id"], ev[-1][1]["message_id"]
        h = {"x-csrf-token": env.csrf["user"]}
        body = {
            "kind": "code",
            "title": " Fizz ",
            "language": "python",
            "content": "print(1)",
            "conversation_id": conv,
            "message_id": mid,
        }
        assert (await env.user.post("/api/ai/artifacts", json=body)).status_code == 403
        r = await env.user.post("/api/ai/artifacts", json=body, headers=h)
        assert r.status_code == 201, r.text
        art = r.json()
        aid = art["id"]
        assert (art["version"], art["title"], art["size"], art["content"]) == (
            1,
            "Fizz",
            8,
            "print(1)",
        )
        assert art["versions"][0]["source"] == "ai"

        url = f"/api/ai/artifacts/{aid}"
        r = await env.user.post(
            f"{url}/versions",
            json={"content": "print(2)", "source": "user", "note": "edit"},
            headers=h,
        )
        assert r.status_code == 201 and r.json()["version"] == 2
        r = await env.user.post(f"{url}/restore", json={"version": 1}, headers=h)
        restored = r.json()
        assert restored["version"] == 3 and restored["content"] == "print(1)"
        assert restored["versions"][-1]["note"] == "restored from version 1"
        v2 = (await env.user.get(f"{url}/versions/2")).json()
        assert v2["content"] == "print(2)" and v2["note"] == "edit"
        assert (await env.user.get(f"{url}/versions/9")).status_code == 404
        assert (
            await env.user.post(f"{url}/restore", json={"version": 9}, headers=h)
        ).status_code == 404
        r = await env.user.patch(url, json={"title": "Renamed"}, headers=h)
        assert r.status_code == 200 and r.json()["title"] == "Renamed" and r.json()["version"] == 3

        listing = (await env.user.get(f"/api/ai/artifacts?conversation_id={conv}")).json()
        assert listing["total"] == 1 and listing["items"][0]["size"] == 8
        assert (await env.user.get(f"/api/ai/artifacts?conversation_id={uuid.uuid4()}")).json()[
            "total"
        ] == 0

        # Another user sees nothing and can change nothing.
        ah = {"x-csrf-token": env.csrf["admin"]}
        assert (await env.admin.get(url)).status_code == 404
        assert (await env.admin.get(f"{url}/versions/1")).status_code == 404
        assert (await env.admin.patch(url, json={"title": "x"}, headers=ah)).status_code == 404
        assert (await env.admin.delete(url, headers=ah)).status_code == 404
        assert (await env.admin.get("/api/ai/artifacts")).json()["total"] == 0
        # Linking someone else's conversation or a message of another conversation is 404.
        other = {**body, "conversation_id": conv}
        assert (
            await env.admin.post("/api/ai/artifacts", json=other, headers=ah)
        ).status_code == 404
        r = await env.user.post("/api/ai/artifacts", json={**body, "message_id": 999999}, headers=h)
        assert r.status_code == 404
        r = await env.user.post(
            "/api/ai/artifacts", json={**body, "conversation_id": None}, headers=h
        )
        assert r.status_code == 422

        # Validation and limits.
        for bad in (
            {**body, "kind": "exe"},
            {**body, "title": ""},
            {**body, "language": "py thon"},
            {**body, "extra": True},
        ):
            assert (
                await env.user.post("/api/ai/artifacts", json=bad, headers=h)
            ).status_code == 422
        big = "é" * (ai_artifacts.ARTIFACT_MAX_BYTES // 2 + 1)  # under the char cap, over 1 MB
        r = await env.user.post(
            f"{url}/versions", json={"content": big, "source": "user"}, headers=h
        )
        assert r.status_code == 413
        bad_source = await env.user.post(
            f"{url}/versions", json={"content": "x", "source": "bot"}, headers=h
        )
        assert bad_source.status_code == 422

        # Deleting the conversation keeps the artifact (link cleared); deleting it removes all.
        assert (
            await env.user.delete(f"/api/ai/conversations/{conv}", headers=h)
        ).status_code == 204
        kept = (await env.user.get(url)).json()
        assert kept["conversation_id"] is None and kept["message_id"] is None
        assert (await env.user.delete(url, headers=h)).status_code == 204
        assert (await env.user.get(url)).status_code == 404


async def test_artifact_version_cap(
    make_env: EnvFactory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1 import ai_artifacts

    monkeypatch.setattr(ai_artifacts, "ARTIFACT_MAX_VERSIONS", 3)
    async with make_env() as env:
        h = {"x-csrf-token": env.csrf["user"]}
        r = await env.user.post(
            "/api/ai/artifacts",
            json={"kind": "markdown", "title": "N", "content": "# 1"},
            headers=h,
        )
        url = f"/api/ai/artifacts/{r.json()['id']}"
        assert r.json()["versions"][0]["source"] == "user"
        codes = [
            (
                await env.user.post(
                    f"{url}/versions", json={"content": f"# {i}", "source": "ai"}, headers=h
                )
            ).status_code
            for i in range(3)
        ]
        assert codes == [201, 201, 409]
        r = await env.user.post(f"{url}/restore", json={"version": 1}, headers=h)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_versions"


# --- transcription ------------------------------------------------------------------------


async def test_transcribe_route(
    make_env: EnvFactory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import transcribe as stt

    webm = {"file": ("x.bin", b"\x1a\x45\xdf\xa3" + b"\x00" * 32, "text/plain")}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "whisper"
        return httpx.Response(
            200,
            json={
                "text": "namaste",
                "language": "hi",
                "duration": 1.0,
                "segments": [{"start": 0, "end": 1, "text": "namaste"}],
            },
        )

    monkeypatch.setattr(
        stt, "make_client", lambda s: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    async with make_env() as env:
        url = "/api/v1/voice/transcribe"
        assert (await env.user.post(url, files=webm)).status_code == 403  # CSRF
        r = await env.post("user", url, files=webm)
        assert r.status_code == 503
        assert r.json()["detail"]["code"] == "transcription_not_configured"
        providers = (await env.user.get("/api/ai/providers")).json()
        assert providers["transcription"]["configured"] is False

        env.app.state.settings = env.app.state.settings.model_copy(
            update={"WHISPER_URL": "http://whisper:8000", "WHISPER_MAX_BYTES": 4096}
        )
        r = await env.post("user", url, files=webm, data={"language": "hi"})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "text": "namaste",
            "language": "hi",
            "duration_s": 1.0,
            "segments": [{"start": 0.0, "end": 1.0, "text": "namaste"}],
        }
        big = {"file": ("a.webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 5000, "audio/webm")}
        assert (await env.post("user", url, files=big)).status_code == 413
        exe = {"file": ("a.webm", b"MZ\x90\x00" * 8, "audio/webm")}
        assert (await env.post("user", url, files=exe)).status_code == 415
        bad_lang = await env.post("user", url, files=webm, data={"language": "fr"})
        assert bad_lang.status_code == 422
        providers = (await env.user.get("/api/ai/providers")).json()
        assert providers["transcription"]["configured"] is True
