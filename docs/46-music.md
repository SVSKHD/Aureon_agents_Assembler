# 46 — Aureon Music: licensed library, recommendations and CPU renders

A central music service for Aureon's own agents and for external applications (first consumer: Aquakart). It keeps
a library of licensed tracks with their licence evidence, analyses them (tempo, energy, waveform, usable segments),
recommends tracks for a piece of content, and renders short social videos (Reels, Stories, Shorts) with CPU FFmpeg.

    /api/v1/music/...           machine API: scoped API keys (or Aureon tokens with music:* scopes)
    /api/v1/music/admin/...     client and key management: signed-in Aureon admins (session + CSRF)

Code: `app/music/` (contracts, scopes, storage, auth, library, providers, media, analysis, recommend, render, jobs,
fetch, streaming, cleanup), `app/api/v1/music.py`, `app/api/v1/music_admin.py`, `app/workers/music.py`,
`app/schemas/music.py`, `app/models/music.py`, migration `alembic/versions/20261217_0037_music_library.py`,
`scripts/music_import.py`, `scripts/export_music_openapi.py`. OpenAPI (music paths only): `docs/openapi-music.json`.
Example requests: `docs/music-examples.http`. Aquakart integration guide: `docs/47-aquakart-music-integration.md`.

**State of the library: 0 tracks imported.** The Pixabay and Mixkit licence pages could not be fetched from the build
environment (hosts unreachable), so nothing here asserts what those licences allow, and no track was downloaded or
imported. The 40-track starter library is a task for an administrator: download each track on the provider's own site,
under that provider's licence, check the licence terms, and import it with the evidence (section 9).

## 1. Architecture

| Piece | Where it runs | What it does |
|---|---|---|
| Music API | the existing `aureon-api` container (FastAPI) | Auth, library reads, uploads into staging, recommendations, render submission, signed downloads |
| Music worker | `music-worker` (container `aureon-music`), opt-in compose profile `music`, image built from the `music` Dockerfile stage (runtime + ffmpeg) | Validates and analyses new tracks, makes previews, runs render jobs, delivers outputs, cleanup |
| Postgres | schema `music` | `clients`, `api_keys`, `tracks`, `track_usage`, `render_jobs` (source of truth for every state) |
| Redis | existing instance | Wake-up list `MUSIC_QUEUE_KEY` (`aureon:music:wake`, capped at 100 entries) and the rate limiters |
| Files | HDD under `DATA_ROOT/music` | Permanent library and previews; temporary staging and renders |

The API never runs FFmpeg on uploaded audio: it streams the upload into staging, checks magic bytes and size, hashes it
(SHA-256 dedup) and stores the master as a `pending` track. The worker validates it with FFprobe, analyses it, makes
the preview and marks it `ready` (or `rejected`). Render jobs are claimed by the worker with `FOR UPDATE SKIP LOCKED`;
the Redis list only wakes it, and a lost wake-up is covered by polling every `MUSIC_POLL_SECONDS`.

Storage layout (`app/music/storage.py`; every name is built from a SHA-256 or a UUID, never from client text):

    DATA_ROOT/music/library/<sha[:2]>/<sha>.<ext>   permanent masters                     never cleaned
    DATA_ROOT/music/previews/<track_id>.mp3          permanent previews (rebuildable)      never cleaned
    DATA_ROOT/music/inbox/                           admin-managed import drop folder      never cleaned
    DATA_ROOT/music/staging/<uuid>.part              uploads in flight                     temporary (1 h)
    DATA_ROOT/music/renders/<job_id>/                render work dir + output.mp4          temporary (TTL)

Cleanup deletes only under `staging` and `renders`, through one function that resolves paths (symlinks included) and
refuses anything inside the library or previews.

## 2. Authentication

- **API keys per application.** An admin creates a *client* (slug, name, allowed scopes, optional per-client rate limit
  and active-render cap) and issues *keys* for it. A key is `amk_<8 chars>_<43 chars>` (256 bits). Aureon stores
  SHA-256(key) and the public prefix only; the plaintext is returned once, with `Cache-Control: no-store`. A key's
  scopes must be within its client's (422 `scope_not_allowed`); the effective scopes are key ∩ client, so narrowing a
  client narrows every key at once. Keys expire after `expires_in_days` (default 365) and can be revoked.
- **Every refusal is the same 401** (`unauthorized`, "invalid or expired API key"): unknown, revoked, expired key or a
  disabled client look identical.
- **Aureon orchestrator tokens** (audience `aureon`) are accepted when they carry `music:*` scopes (docs/41). They
  count only for those scopes; `music:admin` from a token needs a `user:` subject. Tokens have no client, so they
  cannot submit renders (403 `client_required`).
- **Admin routes** (`/api/v1/music/admin/*`) use the normal Aureon admin session cookie and CSRF header.
- The machine routes never read the session cookie, so they need no CSRF. They are hidden from the UI manifest.

### Scopes

| Scope | Allows |
|---|---|
| `music:read` | List and read tracks, categories, health, the client's own stats |
| `music:preview` | Stream the low-bitrate MP3 preview of a track (HTTP Range) |
| `music:recommend` | Ask for recommendations |
| `music:render` | Submit, read and cancel the client's own render jobs; record a manual pick (`/usage`) |
| `music:upload` | Upload or import licensed tracks (private to the client unless the caller is an admin) |
| `music:write` | Edit metadata of tracks the client owns |
| `music:delete` | Archive tracks the client owns |
| `music:admin` | Everything: shared library, purge, inbox import, global stats, every job |

A consumer such as Aquakart gets `music:read`, `music:preview`, `music:recommend`, `music:render`
(`CONSUMER_SCOPES`). Missing scope: 403 `{"code": "insufficient_scope", "required": "<scope>"}`.

### Rate limits and caps

| Limit | Default | Answer |
|---|---|---|
| Requests per client per minute (fixed window, Redis) | `MUSIC_RATE_PER_MINUTE` = 120, or the client's `rate_limit_per_minute` | 429 `rate_limited` + `Retry-After` |
| Failed authentications per client IP per minute | `MUSIC_FAILED_AUTH_PER_MINUTE` = 30 | 429 `too_many_failed_attempts` + `Retry-After` (even for a good key) |
| Signed downloads per IP per minute | `MUSIC_RATE_PER_MINUTE` | 429 `rate_limited` |
| Queued renders (all clients) | `MUSIC_RENDER_QUEUE_MAX` = 20 | 429 `queue_full` |
| Queued + running renders per client | client's `max_active_renders`, else `MUSIC_RENDER_MAX_ACTIVE_PER_CLIENT` = 5 | 429 `too_many_active_jobs` |
| Upload size | `MUSIC_MAX_UPLOAD_BYTES` = 60 MiB (nginx: 61 MiB on the upload route only) | 413 `too_large` |

The caps are checked under a Postgres advisory lock, so concurrent submissions cannot slip past them. If Redis is down
the request limiters **fail open** (requests are served; the render caps still hold) and the failed-auth limiter
cannot block.

### Audit events (`audit.audit_events`)

`music_client_created`, `music_client_updated`, `music_key_created`, `music_key_revoked`, `music_key_regenerated` (actor: the admin user),
`music_track_uploaded`, `music_track_imported`, `music_track_updated`, `music_track_archived`, `music_track_purged`,
`music_render_submitted`, `music_render_cancelled` (actor: the client slug and key prefix, or the token subject).
A key is never written to the log or the audit trail, only its prefix. Worker outcomes are in the job row and the
structured log (`music_job_finished`, `music_track_ready`, ...), never FFmpeg stderr in a response.

## 3. Endpoints

Base path `/api/v1/music`. All bodies are JSON unless stated; every request model rejects unknown fields (422).
Errors from the music modules are `{"detail": {"code": "<stable_code>", "message": "..."}}`; pydantic validation
errors are FastAPI's usual `{"detail": [...]}` list with 422.

| Method and path | Scope | Request | Success | Notable errors |
|---|---|---|---|---|
| `GET /health` | read | — | 200 `HealthOut`: status ok/degraded, database, storage summary, worker heartbeat, queue counts | 401, 403, 503 `music_disabled` |
| `GET /categories` | read | — | 200 `{items: [{id, label, track_count}]}` (ready tracks the caller can see) | |
| `GET /tracks` | read | query: `q`, `provider`, `category`, `mood`, `genre`, `instrumental`, `commercial_only`, `min/max_duration_s`, `min/max_bpm`, `min/max_energy`, `status`, `sort` (created, title, duration, bpm, energy, usage), `order`, `page`, `page_size` (≤ 100) | 200 `TrackPage {items, total, page, page_size}` | 422 (bad query) |
| `GET /tracks/{id}` | read | — | 200 `TrackOut` with `waveform` (200 peaks) and the client's `usage_count`, `last_used_at` | 404 `not_found` |
| `GET /tracks/{id}/preview` | preview | optional `Range`, `If-Range` | 200/206 `audio/mpeg` (96 kbps preview, never the master) | 404 `preview_not_ready`, 416 |
| `POST /tracks/upload` | upload | multipart: `file` (audio) + `metadata` (JSON `TrackMetadataIn`) | 201 `{track, created: true}`; 200 `{created: false, duplicate_of}` for audio already stored | 413 `too_large`, 415 `unsupported_format`, 422 `invalid_metadata`, 403 `shared_requires_admin`, 409 `duplicate_audio`/`duplicate_provider_track`, 507 `insufficient_storage` |
| `POST /tracks/import` | upload | `{inbox_file \| url, metadata}` (exactly one source) | 201 / 200 as upload | 403 `inbox_requires_admin`, 404 `inbox_file_not_found`, 403 `url_import_disabled`, 422 fetch refusals |
| `PATCH /tracks/{id}` | write | `TrackUpdateIn` (owned tracks; `status` admin only) | 200 `TrackOut` | 404, 403 `not_owner`/`status_requires_admin`, 422 `invalid_licence` |
| `DELETE /tracks/{id}?purge=` | delete | — | 204 (archive; files kept). `purge=true` (admin) deletes row, master, preview | 403 `purge_requires_admin`, 409 `track_in_use` |
| `POST /tracks/{id}/usage` | render | `{context: "selected", external_ref?}` | 204 (records a manual pick) | 404 |
| `POST /recommend` | recommend | `RecommendIn` (title, description, product_category, caption, brand_tone, mood, categories, target_duration_seconds, previously_used, instrumental_only, commercial_only, exclude_recent, limit ≤ 10, use_ai) | 200 `{items: [{rank, score, track, segment, reasons}], inferred_categories, inferred_moods, strategy, excluded_recent}` | 422 |
| `POST /render` | render | `RenderIn` (section 6); optional header `Idempotency-Key` equal to the body's key | 202 `{job, created: true}`; 200 `{created: false}` replay | 422 `idempotency_key_mismatch`, 409 `idempotency_conflict`, 422 `licence_not_eligible`, 404 `track_not_found`, 409 `track_not_ready`, 422 `host_not_allowed`/`ip_literal_refused`/`port_refused`/`scheme_refused`/`fetch_disabled`/`delivery_disabled`/`duration_too_long`/`too_many_inputs`, 429 `queue_full`/`too_many_active_jobs`, 507 `insufficient_storage`, 403 `client_required` |
| `GET /jobs/{id}` | render | — | 200 `JobOut` (status, progress, attempts, error_code/error, output {url, url_expires_at, size_bytes, sha256, probe}, delivery) | 404 (another client's job too) |
| `DELETE /jobs/{id}` | render | — | 200 `JobOut`: queued → `cancelled`; running → `cancel_requested` (worker stops FFmpeg); finished → output removed, `expired` | 404 |
| `GET /stats` | read | — | 200 client view (`scope: client`) or global with storage report (`music:admin`) | |
| `GET /renders/{id}/file?exp=&sig=` | none (signed URL) | optional `Range` | 200/206 `video/mp4`, `Content-Disposition: attachment`, `Cache-Control: private, no-store` | 403 `invalid_signature` (bad or expired), 404 `not_available` (no output, expired, cancelled), 429 |

Admin routes (`/api/v1/music/admin`, admin session + `x-csrf-token`):

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `GET /clients` | — | 200 `{items: [ClientOut]}` | 401/403 |
| `POST /clients` | `{slug, name, scopes, rate_limit_per_minute?, max_active_renders?}` | 201 `ClientOut` | 409 `client_exists`, 422 |
| `PATCH /clients/{id}` | `{name?, scopes?, rate_limit_per_minute?, max_active_renders?, active?}` | 200 | 404 |
| `GET /clients/{id}/keys?active=` | `active=true`: only keys that authenticate now | 200 `{items: [KeyOut]}` (prefixes only; `active` per key) | 404 |
| `POST /clients/{id}/keys` | `{name, scopes?, expires_in_days?}` | 201 `{key, api_key}` (plaintext once, `no-store`) | 422 `scope_not_allowed` |
| `DELETE /clients/{id}/keys/{key_id}` | — | 200 `KeyOut` with `revoked_at` | 404 |
| `POST /clients/{id}/keys/{key_id}/regenerate` | `{expires_in_days?}` (default: the old key's lifetime) | 201 `{key, api_key}` (plaintext once, `no-store`); the old key is revoked in the same commit | 404, 409 `key_revoked`, 422 `no_scopes` |

The dashboard manages all of this under Settings → Music API: create a client, issue a key (shown once,
copy-to-clipboard, then dropped from memory), list active keys, revoke, regenerate.

## 4. Providers and licence rules

Providers live in `app/music/providers.py` (`pixabay`, `mixkit`, `manual`; more via `register_provider`). Every
built-in provider has `api_download: false`: **nothing is downloaded from a provider automatically, and nothing is
scraped.** `licence_url` only says where an administrator reads the terms; the evidence is recorded per track.

A track may be used commercially only when every rule passes (`licence_problems() == []`):

1. the provider is registered;
2. `licence_status` is `allowed` (not `prohibited`, not `unknown`);
3. the licence has not expired (`licence_expires_at`);
4. evidence is recorded (`licence_evidence.document_url` or `.reference`; also `captured_at`, `evidence_sha256`, notes);
5. `commercial_use` is true on the track;
6. for `manual` uploads: the uploader confirmed they hold the rights (`rights_confirmed` → `rights_confirmed_by`).

The default is refusal. Ingest refuses contradictory records (`allowed` without evidence, `commercial_use` without
`allowed`, `manual` without `rights_confirmed`). `TrackOut.licence` shows `eligible_for_commercial_use` and the
problems. Renders with `commercial: true` (the default) refuse a non-eligible track with 422 `licence_not_eligible`;
recommendations with `commercial_only: true` (the default) never return one.

Visibility: tracks added by an admin (or an admin key) are `shared` by default; tracks uploaded by a client are
`private` to that client. A client sees shared tracks plus its own private tracks, nothing else.

## 5. Audio analysis and recommendations

Analysis (`app/music/analysis.py`, numpy only, deterministic) runs in the worker on mono 22.05 kHz PCM decoded by
FFmpeg:

- **loudness_db**: mean frame RMS in dBFS. **energy** (0..1) = 0.6 × loudness term + 0.4 × activity (spectral flux and
  onset density). An admin-supplied `energy` or `bpm` wins over the computed one.
- **bpm**: onset-strength envelope (SuperFlux-style spectral flux over 24 log bands), autocorrelation over 60–200 BPM
  with a log-normal prior around 110 BPM and octave correction. `null` for material without a periodic beat (a pure
  tone, a static pad, noise).
- **waveform**: 200 peak values 0..1. **segments**: the best windows of 10, 15, 30 and 60 s (scored on energy and
  steadiness, labelled intro/build/peak/steady/outro/full), used as default start points for renders.
- Category and mood *suggestions* are stored in `analysis` as hints; categories given by an admin always win.

These are heuristics: they rank well on clean material but can misread tempo on rubato or beat-less music.

Recommendations (`app/music/recommend.py`, no model call by default): the request text is mapped through a keyword
lexicon to category weights, moods and a target energy (water purifier / RO / softener → `nature-water` + `technology`,
calm moods, moderate energy). Hard exclusions first: `previously_used` ids, tracks the client used in the last
`MUSIC_RECENT_USE_DAYS` days (`exclude_recent`), tracks with vocals (`instrumental_only`), non-eligible licences
(`commercial_only`). Score = 0.40 category + 0.15 mood + 0.15 energy + 0.10 duration/segment fit + 0.05 instrumental,
+0.10 for premium-style categories for Aquakart, −0.03 per earlier use by the client (max −0.15). Ties break by lower
usage, then id, so the same inputs give the same order. With `MUSIC_RECOMMEND_AI=true` and `use_ai: true` Claude may
re-order the top 10 (only tracks that already passed every exclusion); any failure falls back to the deterministic
order. Each item carries the best segment for `target_duration_seconds`.

Usage history (`music.track_usage`): one row per successful render with music (`render`, with job id and
`external_ref`) and per `POST /tracks/{id}/usage` (`selected`).

## 6. Rendering

Modes: `image` (one image), `slideshow` (two or more images, per-image `duration_seconds` or an even split), `video`
(one video; looped if short, trimmed if long; `mix_with_source` keeps the clip's own audio under the music). `music`
is optional (none = a silent video, no audio stream). Music options: `track_id`, `start_seconds` (default: the best
segment), `volume`, `fade_in_seconds` (0.5), `fade_out_seconds` (1.0), `loop` (true).

Output defaults (`OutputSpec`): **1080×1920, 30 fps, 10 s, `fit: cover`, H.264 High `crf 23` `preset veryfast`,
yuv420p, AAC-LC 128 kbps 48 kHz stereo, MP4 with `+faststart`**, metadata and chapters stripped. Limits: 160–3840 px
(even), 1–60 fps, ≤ `MUSIC_RENDER_MAX_SECONDS` (180), ≤ `MUSIC_RENDER_MAX_INPUTS` (20) inputs, audio ≤ 128 kbps.

FFmpeg argv (built by `render.build_plan`, never a shell string): `-nostdin -hide_banner -nostats -loglevel error -y
-progress pipe:1 -filter_complex_threads N`, then for each input `-protocol_whitelist file,pipe` and the input as
`file:<absolute path>` (inside the job's work dir or the library only, else `bad_path`); filter graph
`scale…force_original_aspect_ratio=increase,crop` (cover) or `…decrease,pad` (contain), `setsar=1,fps,format=yuv420p`;
music chain `apad,atrim,asetpts,volume,afade in/out,aresample=48000,aformat=fltp:stereo`; output `-c:v libx264
-preset … -crf … -profile:v high -pix_fmt yuv420p -r fps -g 2×fps -c:a aac -profile:a aac_low -b:a …k -ar 48000 -ac 2
-t dur -movflags +faststart -map_metadata -1 -map_chapters -1 -threads N -f mp4`.

Lifecycle: `queued` → `running` → `succeeded` | `failed` | `cancelled`; `expired` after the output is removed.

- **Inputs** are fetched by the worker with the SSRF-guarded fetcher from `MUSIC_FETCH_HOSTS` only (the API checks the
  host list, scheme, port and IP literals at submit), saved as `input-N` (never the remote name) and validated
  (PNG/JPEG/WebP ≤ 8192 px; MP4/MOV/WebM ≤ 4096 px, ≤ 600 s).
- **Validation**: the output is probed and must match the request (mp4, faststart, duration ± max(0.25 s, 2 frames),
  h264, yuv420p, size, fps ± 0.5, AAC LC 48 kHz ≤ 130 kbps measured, or no audio for a silent render); else
  `output_invalid`.
- **Retries**: retryable failures (timeouts, 5xx/429 from fetch or delivery) are requeued until
  `MUSIC_RENDER_MAX_ATTEMPTS` (2); others fail at once with a stable `error_code`.
- **Timeouts**: `MUSIC_RENDER_TIMEOUT_SECONDS` (300) per FFmpeg run (process group killed), plus an RLIMIT_CPU.
- **Cancellation**: queued jobs are cancelled at once; for running jobs the worker polls `cancel_requested` every
  `MUSIC_POLL_SECONDS` (≤ 2 s), kills FFmpeg and removes the work dir. SIGTERM requeues running renders without
  consuming an attempt.
- **Idempotency**: `idempotency_key` (8–128 chars `[A-Za-z0-9._:-]`) is unique per client. The same body returns the
  same job (200, `created: false`); a different body is 409 `idempotency_conflict`. An `Idempotency-Key` header, when
  sent, must equal the body's key.
- **Concurrency**: `MUSIC_RENDER_CONCURRENCY` renders at once per worker (default 1), `MUSIC_RENDER_THREADS` FFmpeg
  threads each. Several workers may run: claims use SKIP LOCKED and a lease renewed every 30 s; a crashed worker's
  lapsed jobs are requeued (or failed with `worker_stopped` when out of attempts).
- **Delivery**: `signed_url` (default) — `GET /jobs/{id}` returns a URL
  `<MUSIC_PUBLIC_BASE_URL>/api/v1/music/renders/<id>/file?exp=…&sig=…`, HMAC-SHA256 with a key derived from
  `SECRET_KEY`, valid `MUSIC_URL_TTL_SECONDS` (3600) and never beyond the output's `expires_at`; each GET of the job
  mints a fresh URL. `put` — the worker PUTs the MP4 (`Content-Type: video/mp4`) to a pre-signed HTTPS URL on a host in
  `MUSIC_DELIVERY_HOSTS`; `delivery.status` becomes `delivered` (or the job fails with `delivery_failed`).
- **Outputs** are kept `MUSIC_RENDER_TTL_HOURS` (24) and then expired by cleanup; a client can remove one sooner with
  `DELETE /jobs/{id}`.

## 7. Security

- **SSRF guard** (`app/music/fetch.py`): https only, no credentials, port 443, no IP-literal or numeric hosts, exact or
  `*.domain` allowlist match, every DNS answer must be public unicast (private, loopback, link-local, CGNAT, reserved,
  multicast and IPv4 embedded in IPv6 refused), connection pinned to the vetted IP (TLS SNI and certificate still use
  the name, so DNS cannot be re-bound), no redirects, no env proxies, `Accept-Encoding: identity`, byte caps on
  `Content-Length` and while streaming, total deadline.
- **Sandboxed FFmpeg/FFprobe** (`app/music/media.py`): `create_subprocess_exec` only, environment `{PATH, LANG=C}`, own
  session (whole process group SIGKILLed on timeout or cancel), rlimits in the child: address space
  `MUSIC_FFMPEG_MEMORY_MB`, CPU time, file size, open files, no core dumps. Every input is read with
  `-protocol_whitelist file,pipe`; validation probes also pass `-format_whitelist` (audio/image/video demuxers only),
  so a playlist, concat list or HLS manifest is never parsed. Paths are passed as `file:<absolute path>`.
- **File validation**: magic bytes at upload (PNG/HTML/text/SVG refused with 415) and FFprobe in the worker (one audio
  stream, allowed container that agrees with the magic bytes, 5–900 s, sane sample rate and channels). A file with an
  MP3 header and garbage behind it is staged and then `rejected` by the worker; it is never listed, recommended or
  renderable.
- **No public source audio**: masters are never served; previews only to authenticated callers with `music:preview`;
  renders only through short-lived signed URLs. Responses never carry storage paths, key hashes, lease fields or
  FFmpeg stderr.
- **Isolation**: clients see shared + their own private tracks and only their own jobs, usage and stats (another
  client's job is 404). Inbox import, shared uploads, purge and global stats need `music:admin`.

## 8. Cleanup and capacity

The worker runs `cleanup.cleanup_once` every 10 minutes: finished outputs past `expires_at` are removed and the job
becomes `expired` (row kept until `MUSIC_JOB_RETENTION_DAYS`, 30); staging files older than 1 h are removed; render
dirs with no live job are removed (after a 1 h grace for dirs without a row); finished rows older than the retention
are deleted. Library, previews and inbox are never touched.

Capacity guards: uploads and renders are refused with 507 while free space on `DATA_ROOT` is below
`MUSIC_MIN_FREE_GB` (5); renders also while `DATA_ROOT/music/renders` is above `MUSIC_RENDER_STORAGE_MAX_GB` (20).
`GET /health` reports `storage.ok` and free bytes; `GET /stats` with `music:admin` returns the full disk report
(library, previews, renders, staging, inbox sizes).

## 9. Importing licensed tracks

The library is admin-managed. For each track an administrator:

1. downloads the file on the provider's own site, under its licence (no automation, no scraping);
2. reads the licence terms as they stand that day and keeps a copy (URL, capture date, optional SHA-256 of the copy,
   any receipt or contract reference);
3. imports it with that evidence, by one of:
   - **Inbox + CLI** (recommended for batches): put the files in `DATA_ROOT/music/inbox`, write a manifest (JSON or CSV;
     see `docs/music-import-manifest.example.json`, placeholders only), then
     `docker compose exec api python scripts/music_import.py /data/music/inbox/manifest.json --dry-run` and again
     without `--dry-run`. Each row is ingested as an admin (shared) and committed on its own.
   - **Upload**: `POST /tracks/upload` with an admin key (or a client key for a private track).
   - **Inbox via API**: `POST /tracks/import {"inbox_file": "<plain name>", "metadata": {...}}` (admin only).
   - **URL import** (optional): `POST /tracks/import {"url": "https://...", ...}` only for hosts in
     `MUSIC_IMPORT_HOSTS` (empty = off), through the SSRF guard. This is for the organisation's own storage, not for
     scraping providers.
4. waits for the worker to mark it `ready` (or `rejected`, with `status_reason`).

Target for the first library: 40 tracks spread over the 10 categories (`luxury`, `corporate`, `ambient`, `cinematic`,
`acoustic`, `chill`, `motivational`, `upbeat`, `technology`, `nature-water`), instrumental, with at least 15 tracks
suited to Aquakart (`nature-water`, `luxury`, `ambient`, `corporate`). **Imported so far: 0.**

## 10. Configuration

| Setting | Default | Meaning |
|---|---|---|
| `MUSIC_ENABLED` | `true` | Off: every `/api/v1/music` route answers 503 `music_disabled` |
| `MUSIC_MAX_UPLOAD_BYTES` | 62914560 (60 MiB) | Upload and URL-import size cap (413) |
| `MUSIC_MIN_TRACK_SECONDS` / `MUSIC_MAX_TRACK_SECONDS` | 5 / 900 | Accepted track length |
| `MUSIC_IMPORT_HOSTS` | empty (off) | Comma-separated hosts an admin may import a track from by URL |
| `MUSIC_RATE_PER_MINUTE` | 120 | Requests per client per minute (client override wins); also signed downloads per IP |
| `MUSIC_FAILED_AUTH_PER_MINUTE` | 30 | Failed authentications per IP per minute before 429 |
| `MUSIC_RENDER_CONCURRENCY` | 1 | Renders at once per worker |
| `MUSIC_RENDER_QUEUE_MAX` | 20 | Queued renders across all clients |
| `MUSIC_RENDER_MAX_ACTIVE_PER_CLIENT` | 5 | Queued + running renders per client (client override wins) |
| `MUSIC_RENDER_TIMEOUT_SECONDS` | 300 | Per FFmpeg run |
| `MUSIC_RENDER_MAX_ATTEMPTS` | 2 | Attempts for retryable failures |
| `MUSIC_RENDER_THREADS` | 2 | FFmpeg threads per render / analysis |
| `MUSIC_RENDER_MAX_SECONDS` | 180 | Longest output |
| `MUSIC_RENDER_MAX_INPUTS` | 20 | Images (or video) per render |
| `MUSIC_RENDER_TTL_HOURS` | 24 | How long an output is kept |
| `MUSIC_FETCH_HOSTS` | empty (renders with inputs refused: `fetch_disabled`) | Hosts render inputs may come from |
| `MUSIC_FETCH_MAX_BYTES` | 104857600 (100 MiB) | Per input |
| `MUSIC_DELIVERY_HOSTS` | empty (`put` refused) | Hosts a render may be PUT to |
| `MUSIC_URL_TTL_SECONDS` | 3600 | Lifetime of a signed download URL |
| `MUSIC_PUBLIC_BASE_URL` | empty (relative URLs) | e.g. `https://api.spasta.online` |
| `MUSIC_RECENT_USE_DAYS` | 14 | Recommendations skip tracks a client used this recently |
| `MUSIC_RECOMMEND_AI` | `false` | Allow Claude re-ranking when a request asks for it |
| `MUSIC_MIN_FREE_GB` | 5 | Free space floor on `DATA_ROOT` (507 below it) |
| `MUSIC_RENDER_STORAGE_MAX_GB` | 20 | Render area cap (507 above it) |
| `MUSIC_JOB_RETENTION_DAYS` | 30 | Finished job rows kept |
| `MUSIC_POLL_SECONDS` | 2 | Worker poll / cancel-check interval |
| `MUSIC_QUEUE_KEY` | `aureon:music:wake` | Redis wake-up list |
| `MUSIC_FFMPEG_PATH` / `MUSIC_FFPROBE_PATH` | `ffmpeg` / `ffprobe` | Executables (on PATH in the music image) |
| `MUSIC_FFMPEG_MEMORY_MB` | 1536 | RLIMIT_AS per FFmpeg/FFprobe process |

## 11. Operations

### Deployment

1. Deploy the new API image as usual. Run migration **0037** through the `migrate` one-shot
   (`docker compose run --rm migrate`), which creates schema `music` and its five tables.
2. Migration **0038** grants schema `music` (and `orch`) to the existing app/readonly roles, so the API and the
   worker can use the new tables right after `migrate`. `deploy/sql/roles.sql` lists `music` too; re-running it
   (`scripts/ops/apply-db-roles.sh`) is still the way to reset ownership and grants. Symptom when grants are missing:
   `permission denied for schema music`, the worker crash-loops and `/api/v1/music/admin/clients` answers 500.
3. Set the `MUSIC_*` settings in `.env` (at least `MUSIC_PUBLIC_BASE_URL`, `MUSIC_FETCH_HOSTS`; optionally
   `MUSIC_DELIVERY_HOSTS`, `MUSIC_IMPORT_HOSTS`) and restart the API.
4. Build and start the worker: `docker compose --profile music up -d --build music-worker`. It refuses to start
   without the `DATA_ROOT` marker file or working ffmpeg/ffprobe. Check `GET /api/v1/music/health` (worker `ok`).
   On a server where Postgres sits on its own network (this one: `private-ai_spasta_internal`, joined through the
   untracked `compose.override.yaml` as `spasta-db`), add `music-worker` to that override like the other DB
   workers, or it cannot resolve the Postgres host (`socket.gaierror: [Errno -3]`). Add `music` to
   `COMPOSE_PROFILES` in `.env` so the auto-deploy builds, updates and starts the worker (docs/deploy-automation.md).
5. Reload nginx (the upload route has its own 61 MiB body limit in both vhost configs).
6. As an admin, create the clients and keys (`POST /api/v1/music/admin/clients`, then `/keys`) and hand each key to
   its application's secret store.
7. Import the licensed tracks (section 9).

### Rollback

1. `docker compose stop music-worker` (running renders are requeued; nothing is lost).
2. Set `MUSIC_ENABLED=false` and restart the API: every music route answers 503.
3. Deploy the previous image if the code itself must go.
4. Downgrade migration 0037 **only when the music tables are empty**: the downgrade refuses while any track or render
   job exists ("export their licence evidence first"). Files under `DATA_ROOT/music` are never deleted by a rollback.

### Resource consumption (measured in the build environment)

Measured **in this build/test environment**, not on the production box: 4 vCPU Intel Xeon @ 2.30 GHz, 15 GB RAM,
FFmpeg 6.1.1, `MUSIC_RENDER_THREADS=2`, Python `resource.getrusage(RUSAGE_CHILDREN)` around the call, two runs each.

| Workload | Wall time | FFmpeg CPU time | FFmpeg max RSS | Python (worker side) |
|---|---|---|---|---|
| Default render: 1 image (1600×1200 PNG) → 1080×1920, 30 fps, 10 s, veryfast/crf 23, AAC 128 kbps from a 60 s MP3 | 5.2–6.1 s | 7.1–7.2 s | ≈ 286 MB | < 0.5 s CPU |
| New 60 s track: FFprobe validation + analysis (decode + numpy) + 96 kbps preview | 1.2–1.3 s | 0.5–0.7 s | ≈ 77 MB | ≈ 1.2 s CPU, ≈ 225 MB max RSS (whole process, imports included) |

The output of the default render measured 124.8 kbps audio and 430 KB in total (a static synthetic image; real photos
and video inputs cost more). Plan on roughly one CPU core-second per output second at the defaults, and keep
`MUSIC_RENDER_CONCURRENCY=1` on the shared 4-core box (the container is capped at 2 CPUs and 2 GB).

### Tests

`tests/test_music_*.py` (unit and `db`-marked). The end-to-end suite `tests/test_music_e2e_db.py` drives HTTP and the
in-process worker against Postgres with lavfi-generated media: clients and keys through the admin routes, uploads with
evidence, analysis, browsing, previews with Range, recommendations, renders (including the full default spec checked
with FFprobe), signed downloads, silent renders, licence refusal, cancellation of a queued and a running render, usage
history, cleanup, a second app instance on the same DB and `DATA_ROOT`, 10 concurrent submissions with one key, and
hostile inputs.

    PG_ADMIN_URL=postgresql://postgres:<pw>@127.0.0.1:5432/postgres scripts/test_db.sh tests/test_music_*.py

Regenerate `docs/openapi-music.json` after a schema change: `python scripts/export_music_openapi.py`.

## 12. Limitations

- **Cloudflare Access protects `/api/` on `api.spasta.online`.** External applications must send a Cloudflare Access
  service token (`CF-Access-Client-Id` / `CF-Access-Client-Secret`), or the owner adds an Access bypass policy for
  `/api/v1/music/` (and `CF_ACCESS_BYPASS_PATHS` in the app). The signed download URL is behind Access too: a third
  party (for example a social network fetching the MP4) cannot use it directly; the application downloads it with its
  service token and re-hosts it, or uses `put` delivery.
- **No tracks are imported (0).** The licence pages of Pixabay and Mixkit could not be fetched from the build
  environment; the 40-track library needs an administrator (section 9).
- **Redis down**: the request and download rate limiters fail open; the failed-auth limiter cannot block. Render caps
  (Postgres) still hold.
- **First IP only**: the fetcher connects to the first vetted address of a host; there is no fallback to the other
  addresses if it is unreachable (the job fails or retries).
- **Analysis heuristics**: tempo, energy, segments and category suggestions are signal-processing estimates; check
  them on import and override `bpm`/`energy`/categories when they are wrong.
- One worker process renders on CPU only; there is no GPU path and no autoscaling.
