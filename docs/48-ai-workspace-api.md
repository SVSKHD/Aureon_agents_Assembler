# 48 — AI workspace API (contract and implementation)

The routes ASTRA's AI Chat, Compare, Voice, Tasks/Notes extraction and Artifacts use. Existing
`/api/ai/*` behaviour is unchanged unless stated. All unsafe methods need the session cookie and
`x-csrf-token` (CsrfProtected); every route is owner-scoped (another user's id answers 404).
Errors: `{"detail": {"code", "detail"}}`. Status of each item: **existing** or **new (Aureon PR)**.

**Status:** implemented on branch `claude/ai-workspace` (migration `0039`). This page is the
contract ASTRA builds against, followed by the implementation notes and every deviation
(section "Implementation notes" at the end). Error bodies follow the existing Aureon convention
`{"detail": {"code", "message"}}` (see deviation 1).

## Providers and models — new

`GET /api/ai/providers` (Current)

```json
{
  "default": {"provider": "anthropic", "model": "claude-opus-5-5"},
  "fast": {"provider": "anthropic", "model": "claude-haiku-5-5"},
  "providers": [
    {"id": "anthropic", "name": "Claude", "configured": true, "reason": null,
     "tools": true, "vision": true,
     "models": [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "input_usd_per_mtok": "5", "output_usd_per_mtok": "25", "default": true}]},
    {"id": "google", "name": "Gemini", "configured": false, "reason": "GEMINI_API_KEY is not set", "tools": false, "vision": true, "models": []},
    {"id": "openai", "name": "GPT", "configured": false, "reason": "OPENAI_API_KEY is not set", "tools": false, "vision": true, "models": []}
  ],
  "transcription": {"configured": false, "reason": "WHISPER_URL is not set", "languages": ["en", "te", "hi"]}
}
```

- A model is listed only if the provider reports it (models probe, cached) **and** it has a price
  (built-in table or `AI_MODEL_PRICES`). Unpriced models are never called (existing rule).
- `configured: false` providers are shown, never simulated; `reason` is fixed text (no secrets).
- Gemini and OpenAI answer text only (no tools) in this version.

## Chat — existing, extended

`POST /api/ai/chat` (CsrfProtected, rate limited) — `ChatIn` gains optional fields:

| field | type | meaning |
| --- | --- | --- |
| `provider` | `"anthropic" \| "google" \| "openai"` | default `anthropic`; a conversation keeps the provider it started with (409 `provider_mismatch` otherwise) |
| `model` | string | must be listed by `/api/ai/providers` for that provider (422 `model_not_available`) |
| `tools` | `"auto" \| "none"` | default `auto`; `none` offers no tools (Compare mode, no duplicate writes). Non-Claude providers are always `none` |
| `turn_id` | uuid | client-generated; used by cancel; a repeated `turn_id` answers 409 `duplicate_turn` |

SSE events (additions in bold):

- `meta {conversation_id, agent, **turn_id, provider, model**}`
- `text {delta}`
- `tool {name, status, **id, summary, latency_ms**}` — **status `running` is sent when a tool starts**
- `approval {id, action, summary}`, `suggestion {kind, fields}` (existing)
- `done {conversation_id, message_id, cost_usd, steps, stop_reason, approvals[], text, **provider, model, input_tokens, output_tokens, latency_ms**}`
- **`cancelled {conversation_id, message_id, text}`** — the partial answer was saved with status `cancelled`
- `error {code, message}`

`POST /api/ai/chat/{turn_id}/cancel` — **new** (CsrfProtected) → `202 {"cancelled": true|false}`.
Stops the model stream, saves the partial assistant message (`status: "cancelled"`), settles usage.
Closing the SSE connection alone still does not cancel (existing behaviour).

## Conversations — existing, extended

- `GET /api/ai/conversations?limit&offset&q&archived=false|true|all` — `q` searches titles and
  message text (case-insensitive); default `archived=false`. Items gain `provider, model,
  archived_at, forked_from {conversation_id, message_id} | null, message_count`.
- `GET /api/ai/conversations/{id}` — messages gain `model, provider, status`.
- **`PATCH /api/ai/conversations/{id}`** `{title?, archived?, model?}` → `ConversationOut`.
- **`DELETE /api/ai/conversations/{id}`** → 204 (messages, usage links and attachments references go with it).
- **`POST /api/ai/conversations/{id}/fork`** `{message_id, include: "before" | "through"}` →
  `ConversationOut` of a new conversation holding a copy of the history up to (excluding, or
  including) that visible message. Edit a message = fork `before` it, then send the edited text;
  regenerate an answer = fork `before` the user message that produced it, then resend that text;
  branch = fork `through` any message. History is never edited in place.

## Fast text intelligence — new (fast model, chat budget, CsrfProtected, rate limited)

`POST /api/ai/correct`

```json
{"text": "…≤8000 chars", "mode": "correct|refine|structure|summarize|professional|translate",
 "target_language": "en|te|hi|null", "language_hint": "en|te|hi|mixed|null",
 "vocabulary": ["Astra", "Aureon", "XAUUSD"]}
```
→ `{"text": "…", "mode": "correct", "notes": ["…"], "model": "…", "cost_usd": "0.0004"}`.
Never changes names, dates, numbers, technical terms or meaning; `vocabulary` terms are kept
exactly. `structure` answers Markdown.

`POST /api/ai/extract`

```json
{"text": "…≤20000 chars", "source": "voice|message|conversation|audio|document|selection|artifact",
 "today": "2026-12-22", "timezone": "Asia/Kolkata",
 "projects": [{"id": "p1", "name": "Astra"}], "vocabulary": ["…"]}
```
→
```json
{"tasks": [{"title": "…", "description": "…", "project_id": "p1|null", "checklist": ["…"],
            "date": "YYYY-MM-DD|null", "time": "HH:MM|null", "tags": ["…"],
            "reminder": {"date": "…", "time": "…"} | null, "depends_on": [0], "source_quote": "…"}],
 "notes": [{"title": "…", "markdown": "## Summary …"}],
 "questions": ["When should the Jenkins migration be done?"],
 "model": "…", "cost_usd": "…"}
```
Dates, times and reminders only when the text states them (relative dates resolved against
`today`); otherwise null plus a question. Nothing is written: the browser shows a review panel
and saves through its own task/note services (the workspace rule).

## Artifacts — new (owner-scoped)

- `GET /api/ai/artifacts?conversation_id&limit&offset` → `Page[ArtifactOut]`
- `POST /api/ai/artifacts` `{kind, title, language?, content, conversation_id?, message_id?}` → `ArtifactOut` (version 1)
- `GET /api/ai/artifacts/{id}` → `ArtifactOut` + `content` (current) + `versions [{version, created_at, source, note, size}]`
- `GET /api/ai/artifacts/{id}/versions/{version}` → `{version, content, …}`
- `POST /api/ai/artifacts/{id}/versions` `{content, source: "ai"|"user", note?}` → new current version
- `POST /api/ai/artifacts/{id}/restore` `{version}` → new current version copied from it
- `PATCH /api/ai/artifacts/{id}` `{title?}`, `DELETE /api/ai/artifacts/{id}` → 204

`kind`: `code | html | vue | react | markdown | table | mermaid | chart | json | svg | document`.
Content ≤ 1 MB per version, ≤ 100 versions (oldest beyond kept as metadata only is not needed:
the 101st write answers 409 `too_many_versions`).

## Transcription — new

`POST /api/v1/voice/transcribe` (CsrfProtected) multipart `file` (audio, ≤ 25 MB), `language?`
→ `{"text", "language", "duration_s", "segments": [{"start", "end", "text"}]}`. Forwards to a
self-hosted faster-whisper service at `WHISPER_URL` (internal host, egress-compatible).
503 `transcription_not_configured` when unset; `/api/ai/providers.transcription` says which.

## Limits (nginx)

`/api/ai/attachments` 11 MB, `/api/v1/voice/transcribe` 26 MB (the generic `/api/` stays 2 MB).

## Implementation notes

Code: `app/api/v1/ai.py` (providers, chat, cancel, conversations, correct, extract),
`app/api/v1/ai_artifacts.py`, `app/api/v1/transcribe.py`, `app/ai/providers/`
(Gemini, OpenAI, catalog), `app/ai/turns.py` (cancel registry), `app/ai/assist.py`
(correct / extract), `app/ai/chat.py` (fork, text turns, cancelled saves),
`app/services/transcribe.py`. Tests: `tests/test_ai_workspace_db.py`,
`tests/test_ai_providers.py`, `tests/test_ai_assist.py`, `tests/test_transcribe.py`.

### Deviations from the contract above

1. **Error body:** `{"detail": {"code", "message"}}`, the convention of every existing Aureon
   route, not `{"code", "detail"}`. Validation errors (422 from FastAPI) keep FastAPI's list
   shape.
2. **`vision`** is `true` only for Claude: Gemini and OpenAI turns refuse attachments
   (422 `attachments_not_supported`) in this version.
3. **No server default model for Gemini / OpenAI.** A new Gemini or OpenAI conversation must
   name a `model` (else 422 `model_not_available`); Aureon ships no Gemini or OpenAI price and
   never guesses a model id. `fast.model` is `null` when `AI_MODEL_FAST` and
   `AI_MODEL_ROUTER` are both empty.
4. **Cancel:** an unknown turn id, or another user's, answers 404 `turn_not_found`; the
   caller's own finished turn answers `202 {"cancelled": false}`. The registry lives in the
   API process (one uvicorn process today). A cancelled model call is billed at its reserved
   worst case (providers do not report usage for a closed stream; decision D-48-4).
5. **Status codes:** `POST /conversations/{id}/fork`, `POST /artifacts`,
   `POST /artifacts/{id}/versions` and `POST /artifacts/{id}/restore` answer **201**. The three
   artifact writes return the full `ArtifactDetail` (`ArtifactOut` + `content` + `versions`).
6. **Model choice sticks to a conversation.** Without `model`, a turn uses the conversation's
   own model while it is priced (Claude conversations: the model they started with), so
   changing `AI_MODEL_MAIN` no longer moves existing Claude conversations. Conversations from
   the Ollama / OpenRouter / old Gemini era continue on Claude with `AI_MODEL_MAIN`.
7. **Extract `today`** is optional (default: today in Asia/Kolkata); `timezone` must be an
   IANA name.
8. **Transcription** also answers 413 (`too_large`), 415 (`unsupported_audio`), 502
   (`upstream_error`), 503 (`transcription_unavailable`) and 504 (`timeout`).

### Behaviour worth knowing

- **Providers:** models come from each provider's models endpoint, cached
  `AI_PROVIDER_MODELS_TTL_SECONDS` (600 s); a failing list gives `models: []` and the fixed
  reason "the model list could not be read". Models are sorted by id.
- **Chat:** `tools: "none"` (and every Gemini / OpenAI turn) skips the agent router and uses a
  text-only system prompt that says there are no tools. Gemini / OpenAI turns are charged to
  the `chat` budget and replay as plain text. `tool.summary` is the redacted tool result as
  the model saw it, cut to 300 characters.
- **Cancel** saves the user's message and the partial answer (`status: "cancelled"`); an
  empty partial answer is stored but not visible and is skipped on replay. Consecutive user
  turns (after such a stop, or a fork through a question) are merged into one on replay.
- **Fork** copies rows exactly (Claude's blocks included, so the history still replays
  byte-for-byte) and drops trailing tool steps, so the copy always ends on a readable message.
  `forked_from` survives the source's deletion as the source ids (the conversation link is set
  to null).
- **Search** (`q`) is a case-insensitive substring match on titles and on user / assistant
  message text (`%` and `_` are literal). `message_count` counts visible messages.
- **Delete** removes messages and tool calls; `ai.usage` rows, approvals and artifacts are kept
  with their conversation link cleared; uploaded files expire as usual. Audited
  (`ai_conversation_deleted`).
- **Correct / extract:** the fast model through the Claude gateway (price check, budget,
  redaction). Personal data is replaced by numbered tokens before the call and restored after
  (D-48-5). The answer must be one JSON object, validated with strict Pydantic models, else
  502 `invalid_model_output`. Corrections list vocabulary terms and numbers that went missing
  in `notes`. Extraction drops a date, time or reminder whose task `source_quote` is not in the
  text (and asks a question instead), unknown `project_id`s and forward `depends_on`. Rate
  limit: `AI_ASSIST_REQUESTS_PER_MINUTE` (30) per user, a bucket separate from chat. Nothing is
  written and the text is never logged.
- **Artifacts:** at most 1 MB (UTF-8) per version (413 `content_too_large`), 100 versions
  (409 `too_many_versions`). A version created with a `message_id` has `source: "ai"`, else
  `"user"`; a restore is a new `"user"` version with the note "restored from version N".
- **Transcription:** the audio type is sniffed (WebM, Ogg, WAV, MP3, M4A, FLAC); the request to
  `WHISPER_URL` sends `response_format=verbose_json`, `language` when given and `model` when
  `WHISPER_MODEL` is set, ignores proxy variables and never follows redirects.

### Artifact preview frame (`/sandbox.html`, nginx)

ASTRA renders HTML / React / Vue / SVG artifacts in an iframe of `/sandbox.html` (a static file
of the frontend build). The page receives the generated HTML by `postMessage` and
`document.write()`s it, so it needs inline script. `deploy/nginx/spasta-online.conf` and
`spasta-tailscale.conf` serve it with **its own headers instead of the site-wide ones**:

- `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; form-action 'none'; frame-src 'none'; worker-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'`
  — `sandbox` (without `allow-same-origin`) gives the page an opaque origin: no cookies, no
  storage, no access to the app; it can load or send nothing over the network.
- No `X-Frame-Options: DENY` (`frame-ancestors 'self'` replaces it: only Spasta may frame it).
- `Cache-Control: no-cache`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`,
  plus HSTS and a deny-all `Permissions-Policy`.

Pinned by `tests/test_prod_integration_unit.py`.

### Settings

| Key | Default | |
|---|---|---|
| `GEMINI_API_KEY`, `OPENAI_API_KEY` | unset | secrets (re-auth), never logged or returned |
| `AI_MODEL_PRICES` | `{}` | the only source of Gemini / OpenAI prices (`"<id>"` or `"google:<id>"` / `"openai:<id>"`) |
| `AI_MODEL_FAST` | empty = `AI_MODEL_ROUTER` | correct / extract |
| `AI_ASSIST_REQUESTS_PER_MINUTE` | 30 | correct + extract (and transcribe, own bucket) per user |
| `AI_PROVIDER_MODELS_TTL_SECONDS` | 600 | model list cache |
| `WHISPER_URL` | empty | internal host only (private / loopback IP, container name, `.internal` / `.local` / `.lan`) |
| `WHISPER_MODEL` | empty | sent as `model` when set |
| `WHISPER_TIMEOUT_SECONDS`, `WHISPER_MAX_BYTES` | 300, 25 MiB | |

### Database (migration 0039)

`ai.conversations`: `archived_at`, `forked_from_conversation_id` (FK, SET NULL),
`forked_from_message_id`; provider check allows `google`, `openai`. New `ai.artifacts`
(owner, optional conversation / message links with SET NULL, kind, title, language, current
version) and `ai.artifact_versions` (unique per artifact and version; content, UTF-8 size,
source, note). Grants follow 0038. Downgrade is refused while artifacts or Gemini / OpenAI
conversations exist.
