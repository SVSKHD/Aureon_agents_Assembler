"""POST /api/v1/voice/transcribe: audio -> text through the self-hosted faster-whisper at
WHISPER_URL (docs/44, docs/48; app/services/transcribe.py).

Any signed-in user, CSRF, rate-limited; 503 `transcription_not_configured` while WHISPER_URL is
unset. Nothing is stored and the transcript is never logged. Kept apart from voice.py, whose
navigation route must not reach services or state (tests/test_approval_engine_unit.py).
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel

from app.api.ui import ui_module
from app.api.v1.ai import rate_limit
from app.auth.deps import CsrfProtected, SettingsDep
from app.core.logging import get_logger
from app.services import chat_attachments
from app.services import transcribe as stt

UI_MODULE = ui_module("transcribe", label="Transcription", group="ai", icon="mic", order=45)
router = APIRouter(prefix="/v1/voice", tags=["voice"])
log = get_logger("api.transcribe")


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
