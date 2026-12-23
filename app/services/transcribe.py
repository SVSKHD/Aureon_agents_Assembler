"""Speech to text through a self-hosted faster-whisper (docs/44, owner decision D-48-2).

POST /api/v1/voice/transcribe forwards one audio file to WHISPER_URL's OpenAI-compatible
`/v1/audio/transcriptions` (multipart: file, response_format=verbose_json, optional language
and model) and returns `{text, language, duration_s, segments[{start, end, text}]}`.

- WHISPER_URL must be an internal host (validated in Settings): the audio never leaves the
  server's own network, and no cloud speech service is used. The request ignores proxy
  environment variables and never follows redirects.
- The audio type is sniffed from the bytes (WebM, Ogg, WAV, MP3, MP4/M4A, FLAC); the
  client's filename and content type are never forwarded.
- Errors carry fixed text; the service's body, and the transcript, are never logged.
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.ai.python_only import check_model_call_allowed
from app.core.config import Settings

LANGUAGE_CODES = {"english": "en", "telugu": "te", "hindi": "hi"}
MAX_SEGMENTS = 5000


class TranscriptionError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def sniff_audio(head: bytes) -> tuple[str, str] | None:
    """(media type, extension) of an audio file from its first bytes, or None."""
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm", "webm"
    if head.startswith(b"OggS"):
        return "audio/ogg", "ogg"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "audio/wav", "wav"
    if head.startswith(b"fLaC"):
        return "audio/flac", "flac"
    if head[4:8] == b"ftyp":
        return "audio/mp4", "m4a"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "audio/mpeg", "mp3"
    return None


class _Segment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start: float
    end: float
    text: str = Field(max_length=10_000)


class _Answer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(max_length=1_000_000)
    language: str | None = None
    duration: float | None = None
    segments: list[_Segment] = Field(default_factory=list, max_length=MAX_SEGMENTS)


def make_client(settings: Settings) -> httpx.AsyncClient:
    """The HTTP client for the whisper service (tests replace this)."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.WHISPER_TIMEOUT_SECONDS, connect=5.0),
        follow_redirects=False,
        trust_env=False,  # an internal host: never through an egress proxy
    )


async def transcribe(
    settings: Settings, data: bytes, language: str | None, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    check_model_call_allowed("transcribe.whisper")  # a model call (SR-08)
    if not settings.WHISPER_URL:
        raise TranscriptionError(503, "transcription_not_configured", "WHISPER_URL is not set")
    kind = sniff_audio(data[:16])
    if kind is None:
        raise TranscriptionError(415, "unsupported_audio", "send WebM, Ogg, WAV, MP3, M4A or FLAC")
    media_type, ext = kind
    form: dict[str, str] = {"response_format": "verbose_json"}
    if language:
        form["language"] = language
    if settings.WHISPER_MODEL:
        form["model"] = settings.WHISPER_MODEL
    url = f"{settings.WHISPER_URL}/v1/audio/transcriptions"
    own = client is None
    http = client or make_client(settings)
    try:
        resp = await http.post(url, data=form, files={"file": (f"audio.{ext}", data, media_type)})
    except httpx.TimeoutException:
        raise TranscriptionError(504, "timeout", "the transcription service timed out") from None
    except httpx.HTTPError:
        raise TranscriptionError(
            503, "transcription_unavailable", "the transcription service could not be reached"
        ) from None
    finally:
        if own:
            await http.aclose()
    if resp.status_code != 200:
        raise TranscriptionError(
            502, "upstream_error", f"the transcription service returned HTTP {resp.status_code}"
        )
    try:
        answer = _Answer.model_validate(resp.json())
    except (ValueError, ValidationError):
        raise TranscriptionError(
            502, "upstream_error", "the transcription service sent an unreadable answer"
        ) from None
    said = (answer.language or language or "").strip().lower()
    code = LANGUAGE_CODES.get(said, said)[:16]
    return {
        "text": answer.text.strip(),
        "language": code or None,
        "duration_s": answer.duration,
        "segments": [
            {"start": s.start, "end": s.end, "text": s.text.strip()} for s in answer.segments
        ],
    }


__all__ = ["TranscriptionError", "make_client", "sniff_audio", "transcribe"]
