"""Voice Gateway interfaces (Phase 6, docs/44-voice-sound-interfaces.md). No model runs here.

What this module defines:

- the languages the platform supports (Telugu, English, Hindi) and voice profiles limited to them;
- provider interfaces for speech-to-text, text-to-speech, voice-activity detection, wake-word
  detection and a live bidirectional session;
- the event schema a voice session streams (partial and final transcripts, response chunks,
  interruption, background notifications);
- a registry of the providers the brief names, each declared with its status. Nothing is marked
  available until a service registers through the agent registry (docs/42).

A provider that is not deployed reports `not_deployed`. A provider that depends on a removed
component (Gemini, see docs/40) reports `blocked` with the reason. Nothing is faked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, get_args

SUPPORTED_LANGUAGES: frozenset[str] = frozenset({"te", "en", "hi"})  # Telugu, English, Hindi
EVENT_SCHEMA = "aureon.voice.event/v1"

EventType = Literal[
    "session_started",
    "speech_started",
    "speech_ended",
    "transcript_partial",
    "transcript_final",
    "response_started",
    "response_chunk",
    "response_ended",
    "interrupted",
    "background_notification",
    "error",
    "session_ended",
]
EVENT_TYPES: frozenset[str] = frozenset(get_args(EventType))


class VoiceError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class VoiceProfile:
    """A voice an agent can speak with. Language is limited to the supported set."""

    id: str
    language: str
    provider: str
    voice_name: str
    speaking_rate: float = 1.0
    pitch_semitones: float = 0.0

    def __post_init__(self) -> None:
        if self.language not in SUPPORTED_LANGUAGES:
            raise VoiceError(f"unsupported language {self.language!r}")
        if not 0.5 <= self.speaking_rate <= 2.0:
            raise VoiceError("speaking_rate must be between 0.5 and 2.0")
        if not -12.0 <= self.pitch_semitones <= 12.0:
            raise VoiceError("pitch_semitones must be between -12 and 12")


@dataclass(frozen=True, slots=True)
class VoiceEvent:
    """One event on a voice session. `seq` increases within a session."""

    session_id: str
    seq: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.type not in EVENT_TYPES:
            raise VoiceError(f"unknown voice event type {self.type!r}")
        if self.seq < 1:
            raise VoiceError("seq starts at 1")

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": EVENT_SCHEMA,
            "session_id": self.session_id,
            "seq": self.seq,
            "type": self.type,
            "data": self.data,
        }


@dataclass(frozen=True, slots=True)
class Transcript:
    text: str
    language: str
    final: bool
    confidence: float | None = None


class SpeechToText(Protocol):
    """Streaming recognition. Receives 16 kHz mono PCM frames, yields partial and final text."""

    async def transcribe(
        self, audio: AsyncIterator[bytes], *, language: str, sample_rate: int
    ) -> AsyncIterator[Transcript]: ...


class TextToSpeech(Protocol):
    """Streams audio for a text in a voice profile. Output is raw PCM or an encoded chunk."""

    def synthesize(self, text: str, *, voice: VoiceProfile) -> AsyncIterator[bytes]: ...


class VoiceActivityDetector(Protocol):
    """Decides, per frame, whether speech is present. Used for barge-in and end of turn."""

    def is_speech(self, frame: bytes, sample_rate: int) -> bool: ...


class WakeWordDetector(Protocol):
    def detect(self, frame: bytes, sample_rate: int) -> bool: ...


class LiveVoiceSession(Protocol):
    """A bidirectional session: microphone in, streamed speech out, interruptible at any time."""

    async def run(
        self, microphone: AsyncIterator[bytes], *, profile: VoiceProfile
    ) -> AsyncIterator[VoiceEvent]: ...

    async def interrupt(self) -> None: ...


# Providers the brief names. `status` is declared truth, not a promise of availability.
PROVIDERS: dict[str, dict[str, Any]] = {
    "gemini-live": {
        "kinds": ("live",),
        "languages": ("en", "hi", "te"),
        "status": "blocked",
        "reason": "Gemini is allowed for text chat only (owner decision 2026-12-22, docs/26); "
        "Gemini Live is not built and needs its own decision",
    },
    "indicf5": {"kinds": ("tts",), "languages": ("hi", "te", "en"), "status": "not_deployed"},
    "indic-parler-tts": {
        "kinds": ("tts",),
        "languages": ("hi", "te", "en"),
        "status": "not_deployed",
    },
    "kokoro": {"kinds": ("tts",), "languages": ("en",), "status": "not_deployed"},
    "chatterbox": {"kinds": ("tts",), "languages": ("en",), "status": "not_deployed"},
    # Self-hosted; POST /api/v1/voice/transcribe forwards to it once WHISPER_URL is set
    # (app/services/transcribe.py). Not deployed by this repository.
    "faster-whisper": {
        "kinds": ("stt",),
        "languages": ("te", "en", "hi"),
        "status": "not_deployed",
        "route": "/api/v1/voice/transcribe",
        "setting": "WHISPER_URL",
    },
    "silero-vad": {"kinds": ("vad",), "languages": ("*",), "status": "not_deployed"},
    "openwakeword": {"kinds": ("wake",), "languages": ("en",), "status": "not_deployed"},
}


def provider_status(name: str) -> dict[str, Any]:
    entry = PROVIDERS.get(name)
    if entry is None:
        raise VoiceError(f"unknown voice provider {name!r}")
    return {"provider": name, **entry}


def usable_providers(kind: str, language: str) -> list[str]:
    """Providers that could serve this kind and language. Deployment is still required."""
    if language not in SUPPORTED_LANGUAGES:
        raise VoiceError(f"unsupported language {language!r}")
    names: list[str] = []
    for name, entry in PROVIDERS.items():
        if kind not in entry["kinds"] or entry["status"] == "blocked":
            continue
        if "*" in entry["languages"] or language in entry["languages"]:
            names.append(name)
    return names
