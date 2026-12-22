"""Voice routes.

POST /api/v1/voice/intent: a transcript -> a navigation intent (docs/23-approval-engine.md).
Admin only (with CSRF). Navigation only: the answer is `{intent, route, params, source, note}`
and nothing is read or written besides an optional small Claude call (AI_MODEL_ROUTER).
It never approves, denies, merges or executes anything, whatever the words.

POST /api/v1/voice/transcribe: audio -> text through the self-hosted faster-whisper at
WHISPER_URL (docs/44; app/services/transcribe.py). Any signed-in user, CSRF, rate-limited;
503 `transcription_not_configured` while WHISPER_URL is unset. Nothing is stored.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from app.ai.voice import ClaudeVoiceClient
from app.api.ui import ui_module
from app.api.v1.ai import rate_limit
from app.auth.deps import AdminRequired, CsrfProtected, SettingsDep
from app.core.logging import get_logger
from app.integrations import voice
from app.services import chat_attachments
from app.services import transcribe as stt

UI_MODULE = ui_module("voice", label="Voice", group="ai", icon="mic", order=44)
router = APIRouter(prefix="/v1/voice", tags=["voice"])
log = get_logger("api.voice")


class VoiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcript: str = Field(min_length=1, max_length=voice.MAX_TRANSCRIPT)


class VoiceOut(BaseModel):
    intent: str
    route: str | None
    params: dict[str, str]
    source: Literal["grammar", "model", "none"]
    note: str | None


@router.post("/intent", response_model=VoiceOut)
async def voice_intent(
    _admin: AdminRequired, request: Request, settings: SettingsDep, body: VoiceIn
) -> VoiceOut:
    gateway = getattr(request.app.state, "ai", None)
    model = settings.AI_MODEL_ROUTER.strip()
    client: Any = (
        ClaudeVoiceClient(gateway) if gateway is not None and gateway.configured and model else None
    )
    result = await voice.resolve(body.transcript, client=client, model=model or None)
    log.info("voice_intent", intent=result.intent, source=result.source)  # never the text
    return VoiceOut(**result.as_dict())


class SegmentOut(BaseModel):
    start: float
    end: float
    text: str


class TranscriptOut(BaseModel):
    text: str
    language: str | None
    duration_s: float | None
    segments: list[SegmentOut]


@router.post(
    "/transcribe",
    response_model=TranscriptOut,
    responses={413: {}, 415: {}, 422: {}, 429: {}, 502: {}, 503: {}, 504: {}},
)
async def transcribe(
    current: CsrfProtected,
    request: Request,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
    language: Annotated[Literal["en", "te", "hi"] | None, Form()] = None,
) -> TranscriptOut:
    """One audio file (WebM, Ogg, WAV, MP3, M4A, FLAC; at most WHISPER_MAX_BYTES, 25 MB) to
    text with segments, by the self-hosted faster-whisper (internal host only)."""
    if not settings.WHISPER_URL:
        raise HTTPException(
            503, {"code": "transcription_not_configured", "message": "WHISPER_URL is not set"}
        )
    await rate_limit(request, current.user.id, settings.AI_ASSIST_REQUESTS_PER_MINUTE, "voice-stt")
    try:
        data = await chat_attachments.read_upload(file, settings.WHISPER_MAX_BYTES)
        out = await stt.transcribe(settings, data, language)
    except chat_attachments.AttachmentError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from None
    except stt.TranscriptionError as exc:
        log.warning("voice_transcribe_failed", code=exc.code)
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from None
    log.info("voice_transcribed", size=len(data), segments=len(out["segments"]))  # never the text
    return TranscriptOut.model_validate(out)
