"""Transcription through a self-hosted faster-whisper (app/services/transcribe.py). No network:
httpx.MockTransport plays the whisper service."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.services import transcribe as stt

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
ANSWER = {
    "text": " Call Ravi tomorrow. ",
    "language": "english",
    "duration": 3.2,
    "segments": [{"id": 0, "start": 0.0, "end": 3.2, "text": " Call Ravi tomorrow.", "x": 1}],
}


def _s(settings: Settings, **kw: Any) -> Settings:
    return Settings.model_validate(
        {**settings.model_dump(), "WHISPER_URL": "http://whisper:8000/", **kw}
    )


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (WEBM, "audio/webm"),
        (b"OggS" + b"\x00" * 12, "audio/ogg"),
        (b"RIFF\x00\x00\x00\x00WAVEfmt ", "audio/wav"),
        (b"fLaC" + b"\x00" * 12, "audio/flac"),
        (b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 4, "audio/mp4"),
        (b"ID3\x04" + b"\x00" * 12, "audio/mpeg"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 12, "audio/mpeg"),
    ],
)
def test_sniff_audio(head: bytes, kind: str) -> None:
    found = stt.sniff_audio(head)
    assert found is not None and found[0] == kind
    assert stt.sniff_audio(b"MZ\x90\x00" + b"\x00" * 12) is None


async def test_forwards_verbose_json_and_maps_the_answer(settings: Settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=ANSWER)

    s = _s(settings, WHISPER_MODEL="Systran/faster-whisper-small")
    async with _client(handler) as c:
        out = await stt.transcribe(s, WEBM, "en", client=c)
    assert out == {
        "text": "Call Ravi tomorrow.",
        "language": "en",
        "duration_s": 3.2,
        "segments": [{"start": 0.0, "end": 3.2, "text": "Call Ravi tomorrow."}],
    }
    req = seen[0]
    assert str(req.url) == "http://whisper:8000/v1/audio/transcriptions"
    body = req.content.decode("latin-1")
    assert 'name="response_format"' in body and "verbose_json" in body
    assert 'name="language"' in body and 'name="model"' in body
    assert 'filename="audio.webm"' in body and "audio/webm" in body


async def test_not_configured_and_unsupported(settings: Settings) -> None:
    with pytest.raises(stt.TranscriptionError) as info:
        await stt.transcribe(settings, WEBM, None)
    assert (info.value.status, info.value.code) == (503, "transcription_not_configured")
    with pytest.raises(stt.TranscriptionError) as info:
        await stt.transcribe(_s(settings), b"not audio at all", None)
    assert info.value.status == 415


@pytest.mark.parametrize(
    ("response", "status", "code"),
    [
        (httpx.Response(500, text="secret internals"), 502, "upstream_error"),
        (httpx.Response(200, text="not json"), 502, "upstream_error"),
        (httpx.Response(200, json={"segments": "nope"}), 502, "upstream_error"),
        (httpx.ConnectError("refused"), 503, "transcription_unavailable"),
        (httpx.ReadTimeout("slow"), 504, "timeout"),
    ],
)
async def test_errors_are_fixed_text(
    settings: Settings, response: Any, status: int, code: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(response, Exception):
            raise response
        return response

    async with _client(handler) as c:
        with pytest.raises(stt.TranscriptionError) as info:
            await stt.transcribe(_s(settings), WEBM, None, client=c)
    assert (info.value.status, info.value.code) == (status, code)
    assert "secret" not in info.value.message


def test_the_default_client_ignores_proxies_and_redirects(settings: Settings) -> None:
    c = stt.make_client(_s(settings))
    assert c.follow_redirects is False and c._trust_env is False
