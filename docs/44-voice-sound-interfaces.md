# 44 — Voice and Sound Studio interfaces (Phase 6)

Interfaces, validation rules and tests only. **No model weights are downloaded and no speech or
audio service is deployed.** Code: `app/orchestrator/voice.py`, `app/orchestrator/sound.py`.
Tests: `tests/test_orchestrator_media.py` (34 tests).

A voice or sound service that is built later registers through the agent registry (docs/42) as
a `rest` agent. It reports `healthy` only when it answers its health check.

## Voice Gateway

| Item | What is defined |
|---|---|
| Languages | Telugu (`te`), English (`en`), Hindi (`hi`). Any other language is refused by `VoiceProfile`. |
| Voice profiles | `id`, `language`, `provider`, `voice_name`, `speaking_rate` (0.5–2.0), `pitch_semitones` (−12 to 12) |
| Speech-to-text | `SpeechToText.transcribe(audio, language, sample_rate)`: streamed partial and final `Transcript`s |
| Text-to-speech | `TextToSpeech.synthesize(text, voice)`: streamed audio chunks |
| Voice activity | `VoiceActivityDetector.is_speech(frame, sample_rate)`: drives end-of-turn and barge-in |
| Wake word | `WakeWordDetector.detect(frame, sample_rate)` |
| Live session | `LiveVoiceSession.run(microphone, profile)` yields `VoiceEvent`s; `interrupt()` stops the speech in progress |
| Event schema | `aureon.voice.event/v1`: `{schema, session_id, seq, type, data}` |

Event types: `session_started`, `speech_started`, `speech_ended`, `transcript_partial`,
`transcript_final`, `response_started`, `response_chunk`, `response_ended`, `interrupted`,
`background_notification`, `error`, `session_ended`. Any other type is refused.

Background task notifications use the `background_notification` event, so a voice session can
report a finished task without interrupting the conversation.

### Providers the brief names

| Provider | Kind | Languages | Status |
|---|---|---|---|
| Gemini Live | live | en, hi, te | **blocked**: the owner allowed Gemini for text chat only (2026-12-22, docs/26 D-48-1). Live voice needs its own decision and is never routed to quietly. |
| IndicF5 | tts | hi, te, en | not deployed |
| Indic Parler-TTS | tts | hi, te, en | not deployed |
| Kokoro | tts | en | not deployed |
| Chatterbox | tts | en | not deployed |
| Faster Whisper | stt | te, en, hi | not deployed by this repo; `POST /api/v1/voice/transcribe` forwards to it once `WHISPER_URL` is set (below) |
| Silero VAD | vad | any | not deployed |
| OpenWakeWord | wake | en | not deployed |

`usable_providers(kind, language)` lists the providers that could serve a request. It excludes
blocked providers. "Could" means only that the language and kind fit; a service still has to be
deployed.

### What is not built

- No audio capture, no streaming transport (WebSocket or WebRTC), and no barge-in timing. The
  interface states that interruption exists; it does not implement it.
- No language detection, no profile storage, and no per-user voice preferences.

## Sound Studio

### Commercial licence rule

An asset may appear in a commercial Reel **only** when its record says so. The check, in order:

1. `prohibited` → refused.
2. anything other than `allowed` (including `unknown`) → refused. Third-party audio is never assumed
   to be licensed.
3. an expired licence → refused.
4. no evidence recorded (the licence document or contract reference) → refused.
5. a user upload without the uploader's confirmation of rights → refused.
6. generated narration without the voice licence recorded (`spdx`) → refused.

The default for an unknown record is refusal.

### Reel recipes

| Recipe | Music | Narration |
|---|---|---|
| `image_with_music` | required | none |
| `image_with_narration` | none | required |
| `image_with_music_and_narration` | required | required |
| `silent_reel` | none | none (any audio track is refused) |

`validate_reel(kind, tracks)` returns every problem: a missing track, a track the recipe does not
use, an asset of the wrong kind (a sound effect used as music), and any track that fails the
licence check. An empty list means the plan may go ahead.

### FFmpeg plan

`ffmpeg_plan(kind, image, output, music, narration, duration)` returns an **argument list**, never a
shell string, so no path can inject a command. It refuses:

- paths that are relative, contain `..`, or sit outside `/data/reels`;
- durations outside 1–180 seconds;
- audio inputs that do not match the recipe.

It does not run FFmpeg. Running it is the job of a worker that is not yet built.

### What is not built

- No audio search, preview, library integration, or metadata extraction.
- No mixing or encoding at runtime. The plan is tested; nothing executes it.
- No user-upload pipeline (the record fields exist; the upload does not).
- No route exposes validation. The functions are for the Sound Studio service, once it exists.

## Acceptance

- The three languages are accepted and every other language is refused.
- Every provider the brief names is declared with a status that does not claim availability.
- Gemini Live is blocked and excluded from routing.
- No asset is treated as commercially licensed unless its record says so with evidence.
- No Reel plan reaches FFmpeg as a shell string or with a path outside the reels root.

## Transcription route (owner decision 2026-12-22, D-48-2)

Browser speech recognition is used now; a self-hosted faster-whisper later. The server side is
ready for it:

- `POST /api/v1/voice/transcribe` (any signed-in user, CSRF, rate-limited by
  `AI_ASSIST_REQUESTS_PER_MINUTE` in its own bucket): multipart `file` (WebM, Ogg, WAV, MP3,
  M4A, FLAC, sniffed from the bytes; at most `WHISPER_MAX_BYTES`, 25 MiB; nginx allows 26 MB)
  and optional `language` (`en`, `te`, `hi`). Answer:
  `{"text", "language", "duration_s", "segments": [{"start", "end", "text"}]}`.
- It forwards to `WHISPER_URL` + `/v1/audio/transcriptions` (the OpenAI-compatible shape that
  faster-whisper servers expose) with `response_format=verbose_json`, `language`, and `model`
  when `WHISPER_MODEL` is set. Timeout `WHISPER_TIMEOUT_SECONDS` (300).
- **Internal host only:** `WHISPER_URL` must be a private, loopback or link-local IP, a
  container name, or a name ending `.internal`, `.local` or `.lan` (Settings refuses anything
  else). The request ignores proxy variables and never follows redirects. No egress rule is
  needed (docs/egress.md).
- Unset `WHISPER_URL`: 503 `transcription_not_configured`; `GET /api/ai/providers` reports
  `transcription.configured: false` with that reason. Errors carry fixed text; the transcript
  and the service's body are never logged; nothing is stored.
