"""OpenAI pictures and narration keys, without a network or a database (docs/54-studio.md)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.ai.pricing import TokenUsage
from app.ai.providers.openai import ImageError, create_images, image_cost
from app.core.config import Settings
from app.models.studio import StudioAsset
from app.schemas.studio import StudioImagesIn
from app.studio import narration
from app.studio.errors import StudioError
from app.workers.studio_creative import TOOLS, argv_for, mcp_servers

FIELDS = {"model": "gpt-image-2.6-flare", "prompt": "A dumbbell", "n": 1, "size": "1024x1536"}
VOICE = {"provider": "aiawaaz", "voice_id": "v1", "name": "Devika", "language": "te-IN"}


@pytest.fixture
def priced(settings: Settings) -> Settings:
    price = {"input": Decimal(8), "output": Decimal(30)}
    return settings.model_copy(
        update={
            "OPENAI_API_KEY": SecretStr("sk-test-key"),
            "AI_MODEL_PRICES": {"openai:gpt-image-2.6-flare": price},
        }
    )


def answer(status: int = 200, doc: Any = None, sent: list[httpx.Request] | None = None) -> Any:
    async def handle(request: httpx.Request) -> httpx.Response:
        await request.aread()
        if sent is not None:
            sent.append(request)
        return httpx.Response(status, json=doc, headers={"x-request-id": "req_1"})

    return httpx.MockTransport(handle)


async def test_a_picture_and_its_cost(priced: Settings) -> None:
    sent: list[httpx.Request] = []
    doc = {
        "data": [{"b64_json": base64.b64encode(b"png").decode()}], "model": "gpt-image-2.6-flare",
        "usage": {"input_tokens": 100, "output_tokens": 1000, "total_tokens": 1100},
    }  # fmt: skip
    r = await create_images(priced, FIELDS, (), answer(doc=doc, sent=sent))
    assert (r.pictures, r.request_id) == ([b"png"], "req_1")
    assert image_cost(priced, "gpt-image-2.6-flare", r.usage) == Decimal("0.030800")
    assert str(sent[0].url) == "https://api.openai.com/v1/images/generations"
    assert json.loads(sent[0].content) == FIELDS
    # With pictures to work from, the files are sent, never a URL of this server.
    await create_images(priced, FIELDS, [("0.png", b"REF", "image/png")], answer(200, doc, sent))
    assert sent[1].url.path == "/v1/images/edits"
    assert b'name="image[]"; filename="0.png"' in sent[1].content and b"REF" in sent[1].content


@pytest.mark.parametrize(
    ("status", "error", "code", "cost"),
    [
        (401, {}, "login_refused", "none"),
        (429, {"code": "insufficient_quota"}, "rate_limited", "none"),
        (400, {"code": "invalid_size"}, "request_refused", "none"),
        (400, {"code": "moderation_blocked"}, "content_refused", "unknown"),
        (503, None, "upstream_error", "unknown"),
    ],
)
async def test_refusals_say_whether_money_may_be_gone(
    priced: Settings, status: int, error: Any, code: str, cost: str
) -> None:
    doc = {"error": {**error, "message": "sk-test-key A dumbbell"}} if error is not None else None
    with pytest.raises(ImageError) as e:
        await create_images(priced, FIELDS, (), answer(status, doc))
    assert (e.value.code, e.value.cost) == (code, cost)
    assert "dumbbell" not in e.value.message and "sk-" not in e.value.message


@pytest.mark.parametrize(
    ("exc", "cost"), [(httpx.ConnectError("x"), "none"), (httpx.ReadTimeout("x"), "unknown")]
)
async def test_a_broken_connection(priced: Settings, exc: Exception, cost: str) -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        raise exc

    with pytest.raises(ImageError) as e:
        await create_images(priced, FIELDS, (), httpx.MockTransport(handle))
    assert e.value.cost == cost


async def test_an_answer_without_usage_has_no_known_cost(priced: Settings) -> None:
    r = await create_images(priced, FIELDS, (), answer(doc={"data": "odd"}))
    assert (r.pictures, r.usage, image_cost(priced, "m", r.usage)) == ([], None, None)
    assert image_cost(priced, "gpt-image-2.6-flare", TokenUsage()) == 0


@pytest.mark.parametrize("size", ["1024x1536", "1080x1920", "4096x1024", "16x16", "512x2048"])
def test_picture_sizes(size: str) -> None:
    body = {"prompt": "A dumbbell", "reason": "Cover", "size": size, "idempotency_key": "k" * 8}
    if size == "1024x1536":
        assert StudioImagesIn(**body).size == size
    else:
        with pytest.raises(ValidationError):
            StudioImagesIn(**body)


def spoken(aid: str, text: str, voice: dict[str, str] = VOICE, **kw: Any) -> StudioAsset:
    note = {"id": "a", "text": text, "voice": voice, "key": narration.key_of(text, voice)}
    return StudioAsset(
        id=aid, role="narration", created_at=datetime.now(UTC), **kw,
        meta={"narration": note, "media": {"seconds": 2.5}},
    )  # fmt: skip


def test_only_a_changed_segment_is_missing() -> None:
    have = [spoken("n1", "Hello  there"), spoken("n2", "Second")]
    script = [{"id": "a", "text": "Hello there"}, {"id": "b", "text": "Second!"}]
    rows = narration.plan(script, VOICE, have)
    assert [(r["asset_id"], r["seconds"]) for r in rows] == [("n1", 2.5), (None, None)]
    # Another voice, another file; the voice's display name does not count.
    other = narration.plan(script, {**VOICE, "voice_id": "v2"}, have)
    assert [r["asset_id"] for r in other] == [None, None]
    assert narration.plan(script, {**VOICE, "name": "x"}, have)[0]["asset_id"] == "n1"
    archived = spoken("n1", "Hello there", quarantined_at=datetime.now(UTC))
    assert narration.plan(script, VOICE, [archived])[0]["asset_id"] is None
    with pytest.raises(StudioError, match="voice"):
        narration.plan(script, None, have)
    with pytest.raises(StudioError, match="own id"):
        narration.plan([script[0], script[0]], VOICE, have)


def test_only_listed_services_are_allowed(tmp_path: Path) -> None:
    f = tmp_path / "mcp.json"
    f.write_text(json.dumps({"mcpServers": {"aiawaaz": {"type": "http", "url": "https://x"}}}))
    assert mcp_servers(str(f)) == ["aiawaaz"]
    request = {"model": "opus", "max_turns": 1, "max_usd": "1"}
    argv = argv_for(request, "claude", str(f), ["aiawaaz"])
    assert argv[argv.index("--allowedTools") + 1] == f"{TOOLS},mcp__aiawaaz"
    f.write_text(json.dumps({"mcpServers": {"a,Bash(*)": {}}}))
    with pytest.raises(ValueError):
        mcp_servers(str(f))
    assert mcp_servers(None) == []
