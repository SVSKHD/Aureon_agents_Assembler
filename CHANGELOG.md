# Changelog

## Unreleased: Spasta Studio

- New module [docs/54](docs/54-studio.md), `/api/v1/studio`: MotionDozze, SVSKHD and SevenHills
  Tirupati as separate brands with permissions per person (view, edit, approve, publish,
  connect), folder import, immutable revisions with conflict detection, approvals bound to exact
  media, text and destinations, range streaming without re-hashing, and leased background jobs
  that survive a crashed worker. Aquakart is refused by a database constraint.
- Migration **0059**: schema `studio` (8 tables). Nobody has access until an administrator grants
  it. Downgrade refuses while data exists. `deploy/sql/roles.sql` and the backup list include
  `studio`; the migration grants the rights itself, so roles.sql need not be run.
- Faster media intake: upload pieces side by side and in any order, completion that can be
  repeated, no second copy of a file the project already has, automatic editing copies, and
  separate lanes for file checks and proxies that start at once (NOTIFY). Old clients keep
  working. No migration.
- Publishing to Instagram (reel, image, carousel, story), Threads and YouTube, off by default
  (`STUDIO_PUBLISHING_ENABLED`): logins bound to person, session and brand; posts bound to their
  approval; one post per project and account; a lost answer is looked up, never sent again; late
  posts are missed, not sent. Tested against fakes only. Migration **0060** (3 tables).
- Editor backend: small edits of one scene, clip or track; frame cuts of flattened videos; render
  plans whose parts change only with what they show; resumable uploads; 540-pixel proxies with the
  same frame numbers; exports that reuse every unchanged piece. Imports are probed, so duration,
  codec, size and frame rate are checked when a post is approved. No migration.
- Creative Claude jobs in their own container (`--profile studio-creative`), off by default: money
  is reserved before a job starts, model, turns, time and cost are limited, only missing scenes are
  made, and every run is stored with its reason, tokens and cost. Suggested titles and captions
  through the Claude gateway (new `ai.usage` budget `studio`). Migration **0061** (1 table).
- Calendar per brand and across brands (read from the publications, no second store), weekly posting
  times per brand, hourly platform insights and weekly reports, off by default
  (`STUDIO_INSIGHTS_ENABLED`). Unknown numbers stay unknown; failing posts are tried less often.
  Migration **0062** (4 tables).
- `settings_key check|rotate` also covers Studio logins, `alerts_dispatch` reports Studio posts and
  accounts, and OAuth client secrets, upload ids and media URLs are redacted from logs.
- New opt-in worker `python -m app.workers.studio` (compose profile `studio`).
- Archive, restore and delayed deletion of published videos, nightly clean-up of leftovers, and a
  recheck after a restore from backup. Deleting is off by default (`STUDIO_RETENTION_ENABLED`).
- Spasta Studio: the API contract is `docs/openapi-studio.json`, kept equal to the API by a test;
  handoff to the frontend (docs/55) and readiness report (docs/56).
  Migration **0063** (3 columns).
- Creative jobs show their progress (turns, tool calls, tokens) and whether the runner lives; a
  spent turn or money limit and a refused login are named as such. `scripts/studio_creative_selftest.py`
  checks the built image with the real Claude Code and no cost. Migration **0064** (1 column).
- Pictures by OpenAI for a project, off by default (`STUDIO_IMAGE_BUDGET_USD`): bought once per
  request, reserved in Studio's and Aureon's budgets, never repeated by itself. Narration in segments
  with a voice per brand: only changed segments are missing; uploads, or a voice service of the
  creative runner. Tested against stand-ins only. Migration **0065**.
- Studio's own compositor for native timelines, off by default (`STUDIO_COMPOSITOR_ENABLED`): draws
  scenes and mixes sound for a stated part of the editor's features, refuses the others by name, and
  lists what it assumes. Only changed scenes are drawn again. No model, no cost, no migration.
- The B8 reference code (`app/studio/b8`, never reachable in production) and its lint and type
  exemptions are gone; everything in use was ported. It stays in the git history.
- Settings live in `app/studio/settings.py`, not `app/core/config.py`: core config is in the
  integrity closure of the released plugin `document.spreadsheet.text@1.0.0`.
- CI installs ffmpeg/ffprobe and fails if they are missing. The market-data tests no longer
  depend on the day of the week.
- Edits for one scene from a wish in words (`.../edit-proposals`), checked, limited to that scene and
  applied only by a person. Edits can no longer leave a v4 project in a form its editor cannot open.
  No migration.
- Library of media and scene templates per brand: kept once by fingerprint, used without a copy, with
  rights, an expiry date that blocks approval, and sharing between the Studio brands. `.glb`, `.blend`
  and `.py` files are accepted as sources and never run. Migration **0066** (1 table).
- Checks of every finished video without AI: damage, length, black, frozen and silent stretches,
  loudness, captions, safe area, logo and rights. A failed check stops an approval until it is accepted
  by name. No migration.
- A stored publishing login can be checked with its platform without posting
  (`POST .../accounts/{id}/check`), administrators see what each platform still needs
  (`GET /publishing/setup`), and an Instagram login without the publishing permission is refused
  when it is connected instead of at the first post. No migration.
- Content performance (`GET .../performance`): posts compared at the same age with their own peers,
  what the better ones have in common, and good posts not yet used on another platform. Fixed rules
  on stored numbers, no AI, no migration.
- Content plan: rules that ask for a new draft on chosen weekdays inside the creative budgets, with an
  end, an accountable person and one try a day (`STUDIO_AUTOMATION_ENABLED`, off); planned drafts in
  the calendar; approved posts can be queued at the next free posting time. Rules never approve or
  post. Migration **0067** (1 table).
- Media backup to another disk, off until `STUDIO_BACKUP_DIR` is set: copies named by fingerprint and
  read back, monthly restore tests, restore of missing, damaged or deleted files, limits on space,
  amount and speed. Retention deletes nothing without a checked copy and a tested restore
  (`STUDIO_DELETE_NEEDS_BACKUP`). Migration **0068** (1 table).
- `scripts/studio_mcp.py`: Studio as MCP tools, as a client of the API with a person's own login.
  Reading by default; `--allow edit|spend|schedule` adds more; approving is never offered. One test
  goes the whole way from a brief to the archive through it. No migration.
- Existing content: scans of production folders outside Studio list videos, covers, scripts, narration,
  sources, posts and numbers by fingerprint, without copying (`STUDIO_CONTENT_ROOTS`, off). Labels for
  topic, format and opening; comparisons, openings, best and weakest posts and more recommendations in
  performance and weekly reports. Migration **0069** (1 table, 1 column).
- Narration says how many characters are missing, and the MCP bridge can plan and add it. Requests that cost
  money, start work or talk to a platform are limited per person. `GET /v1/studio/health` for
  administrators, and an alert when jobs wait for a worker that does not run.
- Spasta Studio fits the Phase 2 editor ([docs/58](docs/58-studio-phase2.md)): timeline schema 5 with
  compositions, scene notes, sources, covers and hashtags (3 and 4 still work); the editor's patches on the
  server (`.../patches`, `.../patches/preview`) and new projects without a folder; Claude's
  `claude-project.json` packages; 26 of the editor's 36 MCP tool names (`serve --editor`), the others refused
  with a reason. No migration.
- The editor's own compositor and sound mix, unmodified, in an opt-in image (`studio-engine`,
  `STUDIO_ENGINE_DIR`): exports look as in the editor. Studio's small compositor was corrected against it and
  no longer draws text. Moving a still layer no longer draws every scene again.

## Unreleased: Places to Visit, trips and the Trip Assistant

- New module [docs/50](docs/50-places.md), `/api/v1/places` and `/api/v1/trips`: saved places
  from Google Maps links (short links expanded by reading only the `Location` header through
  the new SSRF-safe `app/core/safe_http.py`; the Maps page is never fetched), explicit search,
  manual places, duplicates (same provider place, or the same name within 75 m → 409
  `duplicate_place`), collections, visit history, bulk actions, provider refresh, photos as a
  302 to a fresh provider URL, trips with day-by-day stops, bulk schedule, duplication with day
  shifting, deterministic routes (haversine estimates; Routes API optional) and conflicts,
  export and delete-all. Every row is owner-scoped (404 for others, admins included).
- Providers ([docs/places/providers.md](docs/places/providers.md)): Google Places API (New)
  when `GOOGLE_MAPS_API_KEY` is set (minimal field masks; only the place id kept beyond 30
  days; photo bytes, names and `photoUri` never stored; a daily `places-cache-cleanup` job
  clears stale Google content), otherwise OpenStreetMap (Nominatim one request/s app-wide,
  Overpass, Wikidata/Commons photos with licences). Verify the terms before enabling.
- Trip Assistant (`POST /trips/{id}/suggest`): Python-only `optimize_order` and `conflicts`;
  ten AI actions gated by `PLACES_AI_ENABLED` (default off), the agent pause, consent, a
  per-action switch, a rate limit and the new `places` budget (`PLACES_AI_BUDGET_USD`, default 0 = refused), all before
  any call. The model only picks provider candidates by key; extra names are verified with the
  provider or returned as `unverified`; days and windows come from Python inside the trip's
  dates. Runs are recorded with steps, model and tokens/cost (null when unknown), and appear in
  the Observatory as the person's own orch runs (never claimed by the worker).
- Deterministic logic registered as 8 built-in plugins (`places.*`, `app/plugins/library/places.py`).
- Migration **0050** (renumbered from 0045; follows the Phase 3 head 0049): schema `places` (8 tables, composite owner keys, one saved place per
  provider id), `ai.usage` budget check accepts `places`, grants as in 0044. Downgrade refuses
  while any places row exists. `deploy/sql/roles.sql` lists `places`: re-run it after migrating.
- New `.env` settings (`app/places/settings.py`, not the admin registry: core config is in a
  released plugin's integrity closure): `GOOGLE_MAPS_API_KEY` (secret), `PLACES_ROUTES_ENABLED`,
  `PLACES_OSM_ENABLED`, `NOMINATIM_CONTACT`, `PLACES_AI_*`, `PLACES_AI_BUDGET_USD` (the `places`
  budget, default 0 = refused) and limits ([docs/50-places.md](docs/50-places.md)). The 8
  `places.*` plugins are added to the closure lock; no released closure changed. New agent `places`. Egress hosts in
  [docs/egress.md](docs/egress.md).

## Unreleased: Fitness (API, Fitness Agent)

- New module [docs/49](docs/49-fitness.md), `/api/v1/fitness`: custom exercises, favourites,
  routines and starter templates (PPL, upper/lower; catalogue exercises only), programs with
  deterministic schedule generation (Monday = 0, rest days included), the schedule (the app links
  its Calendar / Todo / Reminder entries), sessions (pause / resume / complete / abandon, one
  unfinished per user), sets (idempotent on `client_id`), the active workout and its app state
  (versioned, 256 KiB), records from completed non-warm-up sets (never an estimated 1RM), stats
  from real rows only, body measurements, `/changes` with tombstones, a rate-limited audited
  export and an audited delete-all. Every row is owner-scoped: 404 for others, admins included.
- Fitness Agent, `/api/v1/fitness/ai`: six optional workflows (program builder, session and
  weekly review, substitution, progression, voice fallback) through the Claude gateway, gated by
  `FITNESS_AI_ENABLED` (default off), per-user consent and per-workflow switches before any model
  call; strict, grounded outputs; no medical, diet or rehab advice; every call recorded in
  `fitness.ai_invocations` (never content). Registered as agent `fitness` (heartbeat, admin pause,
  orchestrator manifest). New budget `fitness` in `AI_AGENT_BUDGETS_USD`, default 0 (refused).
- Bundled catalogue metadata from free-exercise-db (Unlicense, data only; images excluded because
  their copyright is uncertain): `app/fitness/data/` with a provenance note.
- Migration **0044**: schema `fitness` (12 tables, composite FK sets → sessions, one unfinished
  session per user), `ai.usage` budget check accepts `fitness`, grants as in 0038. Downgrade
  refuses while any fitness row exists. `deploy/sql/roles.sql` lists `fitness`: re-run it after
  migrating.

## Unreleased: AI workspace (providers, Compare, cancel, fork, artifacts, transcription)

- **Owner decision 2026-12-22:** Gemini and OpenAI are text-only chat providers beside Claude
  ([docs/26](docs/26-ai-providers.md), [decisions D-48-*](docs/decisions.md)). Plain httpx
  gateways (`app/ai/providers/`), the only modules naming their hosts (test enforced); keys
  `GEMINI_API_KEY` / `OPENAI_API_KEY` (secrets); no built-in prices (priced only by
  `AI_MODEL_PRICES`); models only as listed by each provider; same redaction, budgets and
  settlement. Egress: `generativelanguage.googleapis.com`, `api.openai.com` when keys are set.
- API ([docs/48](docs/48-ai-workspace-api.md)): `GET /api/ai/providers`; `POST /api/ai/chat`
  gains `provider`, `model`, `tools` (`none` for Compare), `turn_id`, richer `tool`/`done`
  events and a `cancelled` event; `POST /api/ai/chat/{turn_id}/cancel`; conversations gain
  search (`q`), `archived` filter, `PATCH` (title, archive, model), `DELETE`, `POST .../fork`;
  `POST /api/ai/correct` and `/api/ai/extract` (fast model, strict JSON, nothing written);
  `/api/ai/artifacts*` (versions, restore); `POST /api/v1/voice/transcribe` (self-hosted
  faster-whisper at an internal `WHISPER_URL`; 503 until set).
- Migration **0039**: conversation archive / fork columns, `google` / `openai` providers,
  `ai.artifacts`, `ai.artifact_versions` (grants as in 0038).
- nginx: `/api/ai/attachments` 11 MB, `/api/v1/voice/transcribe` 26 MB (both configs).
- Behaviour changes: a Claude conversation keeps the model it started with (changing
  `AI_MODEL_MAIN` affects new conversations); a cancelled model call is billed at its reserved
  worst case; `tool` events now come twice per tool (`running`, then the outcome).

## Unreleased: Music API key regeneration

- `POST /api/v1/music/admin/clients/{id}/keys/{key_id}/regenerate`: a replacement key with the same
  name and scopes (plaintext once, `no-store`), the old key revoked in the same commit; audited as
  `music_key_regenerated` with prefixes only. `GET .../keys?active=true` lists usable keys only, and
  `KeyOut.active` says whether a key authenticates now. No migration.

## Unreleased: Aureon Music (library, recommendations, CPU rendering)

- Centralized licensed music library and media renderer for external applications
  ([docs/46-music.md](docs/46-music.md)); Aquakart is the first consumer
  ([docs/47-aquakart-music-integration.md](docs/47-aquakart-music-integration.md)).
- New schema `music` (migration 0037: clients, hashed scoped API keys, tracks, usage, render
  jobs). No existing table changed; downgrade refuses while tracks or jobs exist.
  `deploy/sql/roles.sql` now grants the app role on `music`: re-run it after migrating.
- API `/api/v1/music`: health, tracks (list/filter/paginate, get, Range preview, upload,
  admin-managed import, patch, archive/purge, usage), categories, deterministic recommendations
  (optional Claude re-rank, off by default), asynchronous renders with idempotency, status,
  cancellation and short-lived HMAC-signed download URLs (or PUT delivery), stats. Admin routes
  `/api/v1/music/admin/*` (session + CSRF) manage clients and keys. Every write is audited.
- Providers: Pixabay, Mixkit (admin-managed import with recorded licence evidence; no
  automated downloads), manual licensed uploads; one entry adds a future provider. SHA-256
  deduplication. Commercial use is refused unless the licence record says so with evidence.
- New opt-in `music-worker` (compose profile `music`, Dockerfile stage `music` with FFmpeg):
  validation, BPM/energy/waveform/segment analysis, previews, sandboxed FFmpeg renders
  (rlimits, protocol and demuxer whitelists), retries, timeouts, leases, cleanup of temporary
  renders (never the library), storage capacity guards. SSRF-guarded input fetch.
- No licensed tracks are included: the library starts empty until an administrator imports them.

## Unreleased: Live market (quotes, live candles, movers, WebSocket)

- Real-time NSE/BSE data on the existing single Dhan feed ([docs/38-live-market.md](docs/38-live-market.md)).
  Deterministic and read-only; no AI, no orders.
- Feed worker: managed subscriptions (`DHAN_FEED_DYNAMIC`, off by default): static + browser
  demand + live universes on one socket, diffs only, full resubscribe on reconnect, capped,
  with subscription metrics. Prev-close receipt time recorded.
- New `market-live` worker (compose profile `dhan`): live quotes with the previous trading
  session's close, session-aligned 1m/5m/15m/1h/1d live bars (partial flags, late/duplicate/
  out-of-order handling), live gainers/losers/unusual volume per universe with coverage and
  scope, live EMA 8/32 + VWAP state of the forming bar. Redis only: tick bars are never stored
  as candles, so confirmed analysis is unchanged.
- API: `GET /api/trading/live/quotes`, `/live/status`, `/live/protocol`, `GET /api/trading/chart`
  (EMA 8/32, session VWAP, crossover markers, sessions), WebSocket `/api/trading/live/ws`
  (cookie session + Origin check, snapshots, coalescing, slow-consumer disconnect, Redis
  resync). `basis=live` on `/stock-signals/market-movers` and `/trending` (default unchanged).
- Screener: `change_pct` filter; `candle: live` now includes today's live bars and the forming bar.
- Existing SSE streams unchanged. `tests/test_route_auth.py` now pins the one WebSocket path.

## Unreleased: Stock Signals (EMA 8/32 + session VWAP)

- Server-side signals for NSE/BSE equities ([docs/37-stock-signals.md](docs/37-stock-signals.md)):
  EMA 8/32 crossovers confirmed by the session VWAP on closed candles only, with cross and
  confirmation times kept apart; trend / mixed / unavailable states (stale counted in trading
  time). Evaluated by a new research-worker lane `stock-signals` after each candle close, with
  history fetched through the existing backfill queue.
- Rankings from the latest run (no Dhan call per request): gainers / losers by real % change,
  trending by a documented 0-100 score (not a probability), unusual volume, coverage and data
  time; `python -m app.services.score_validation` checks the score against history.
- Persisted in-app notifications (crossovers, VWAP confirmations, holding reversals and trend
  changes, weekly candidates) with preferences, dedupe and an SSE stream with Last-Event-ID
  replay. DevOps notifications and Discord alerts unchanged.
- Portfolio signal map from Dhan holdings snapshots (new, written by `dhan-reconcile`) and a
  deterministic, advisory rebalance preview with Dhan delivery charges. No orders.
- `/api/trading/stock-signals/*` (13 routes), five read-only Claude tools, scheduler jobs
  `stock-signals-scan`, `-premarket`, `-eod`, `-weekly`, settings `STOCK_SIGNALS_*`,
  `PORTFOLIO_*`.
- Migrations 0032-0034 (additive): `trading.stock_signal_runs`, `_states`, `_events`,
  `_notifications`, `_prefs`, `trading.holding_snapshots`.
- Fixed: Claude's `get_dhan_screener_results` never found a run (`succeeded` vs `done`).

## Unreleased: MT5 records API (bot 1.7.x)

- New, additive API for the `aureon_mt5_2026` 1.7.x bot ([docs/36-mt5-records.md](docs/36-mt5-records.md)):
  `POST /api/trading/mt5/records` (`aureon.mt5.records/v1`, per-row validation, idempotent by
  `record_id`) and `POST /api/trading/mt5/bars` (`aureon.mt5.bars/v1`, upsert that corrects
  resent bars), both on a new single-purpose bearer `MT5_RECORDS_TOKEN`, gzip, body caps, rate
  limit, hidden from the UI manifest.
- Session reads: `GET /api/trading/mt5/records` (filters, keyset paging), `/records/stats`,
  `GET /api/trading/mt5/bars` (json/csv) and `GET /api/trading/mt5/dataset/crosses`: one row
  per completed EMA 8/32 cross with features and `y_` outcomes, using the bot's `labels.py`
  definitions (json/csv/jsonl).
- Claude tool `mt5_records_summary(symbol, days)` (aggregates only, account login redacted).
- Settings (managed): `MT5_RECORDS_TOKEN`, `MT5_RECORDS_MAX_BATCH` (500),
  `MT5_RECORDS_RATE_PER_MINUTE` (60), `MT5_RECORDS_RETENTION_DAYS` (0 = keep forever).
- Migration 0031 (additive): `mt5.records`, `mt5.bars`. Push/v1 (`/api/trading/mt5/ingest`)
  and its tables are unchanged.

## Unreleased: Claude is the only AI provider

- New `app/ai/` package ([docs/26-ai-providers.md](docs/26-ai-providers.md)). `gateway.py`
  is the only module that imports the `anthropic` SDK (enforced by a test): redaction,
  worst-case budget reservation, prompt caching on tools + system prompt + conversation,
  streaming, SDK retries with backoff, a per-call timeout, and every call logged in
  `ai.usage` (tokens incl. cache read/write, USD cost, latency; never content).
- Budgets: `AI_MONTHLY_BUDGET_USD` (100) and `AI_AGENT_BUDGETS_USD` (investments 40,
  business 30, chat 20, reserve 10), Asia/Kolkata month, enforced under a DB lock.
- Agent loop (max 8 steps) with a tool registry: investment reads (snapshots, screener, MT5
  bot), `propose_trade` (hard risk limits in Python, then an approval; approved = a PAPER
  intent only). Aquakart, Pawsattva and Spasta todo tools exist but are hidden until those
  systems are connected.
- API `/api/ai/*`: chat (SSE), conversations, approvals (admin + password), usage (admin).
  Scheduled daily report (08:30 IST) and weekly review (Sunday 10:00 IST).
- Removed: Gemini, OpenRouter and Ollama clients, the classification filter, model router,
  provider settings, `/api/chat`, `/api/models*`, `/api/conversations*`, `/api/v1/ai/*`.
  Research explanations and the voice fallback now use Claude; the coding agent and
  self-repair have no model (tasks fail / stay queued with the reason).
- Migration 0030 (additive): `ai.conversations.agent`, `ai.messages.blocks`, `ai.tool_calls`,
  `ai.usage`, `ai.approvals`. Egress allowlist and commands: [docs/egress.md](docs/egress.md).

## Unreleased: AI_LOCAL_ENABLED switch (external models only)

- New setting `AI_LOCAL_ENABLED` (default `true`, editable in /settings → AI). When `false`
  the backend never calls Ollama: chat and the agents use only the external chain
  (`AI_DEFAULT_EXTERNAL_PROVIDER` + `AI_EXTERNAL_FALLBACK_PROVIDERS`, e.g. OpenRouter); an
  external failure is an error instead of a local fallback; the startup warm-up and the
  `refresh-model-inventory` job are skipped; `/api/health/ready` drops the Ollama check, so
  the Ollama container can be stopped without failing deploys.
- The classification filter is unchanged. A prompt it keeps local (secrets, personal finance,
  broker, positions, logs, trading/finance conversations) and an agent set to provider
  `ollama` are refused with "local models are disabled", never sent to an external model.
- Local-only features report themselves unavailable: research explanations without an
  external route, the coding agent (`CODE_MODEL`), self-repair (`REPAIR_MODEL`) and the voice
  model fallback (the grammar still works).

## Unreleased: Gemini 3.5 Flash-Lite as the primary external model

- Defaults ([docs/26-ai-providers.md](docs/26-ai-providers.md)): `AI_DEFAULT_EXTERNAL_PROVIDER`
  `gemini`, `GEMINI_DEFAULT_MODEL` / `GEMINI_ALLOWED_MODELS` `gemini-3.5-flash-lite` (a blank
  model means it too), `AGENT_NEWS/VOICE/RESEARCH_PROVIDER` `gemini`. A verified built-in price
  (0.30 / 2.50 USD per million tokens, output incl. thinking) applies when the operator has not
  priced the model; an operator price wins. Enable flags, keys, daily/global caps and
  `AI_RESEARCH_EXTERNAL_ALLOWED` are unchanged. Saved settings and `.env` still take precedence.
- Voice is unchanged (grammar, then optional local Ollama): its module may not import
  services/DB code (approval-safety invariant), so it is not routed to Gemini.
- Trading research explanations follow `AGENT_RESEARCH_PROVIDER`/`_MODEL` (Gemini first where
  `AI_RESEARCH_EXTERNAL_ALLOWED`), record every attempt in `ai.model_calls` (agent
  `trading-research`), and no longer require a local `RESEARCH_AI_MODEL` when external research
  is permitted; without any model they fail visibly.
- `ModelRouter.complete(..., allow_local=False)`: no Qwen call at all when the caller had no
  local model. A successful external answer never triggers a local inference (tested).
- `POST /api/v1/ai/route-check` (admin, CSRF): one fixed public prompt through an agent's real
  route, returning the `ai.model_calls` rows it produced, to verify runtime routing.
- The news job makes no model call (RSS ingest only), so there is nothing to route for News.

## Unreleased: market terminal backend (market-data part 2)

- **Stock screener** ([docs/35-market-data.md](docs/35-market-data.md)): `POST
  /api/trading/screener/run` with the ASTRA-FRONTEND §6 contract (EMA cross incl. 8/32, EMA
  position, price vs EMA, RSI, MACD cross, volume vs average, ADX, VWAP position) over
  NSE/BSE equities, indices, futures or a server watchlist. Reads stored Dhan candles only (no
  Dhan call per scan); confirmed vs live candles; no lookahead; missing, short and stale
  history is counted in `coverage`, never reported as a match. Small universes answer inline
  (200); larger ones are queued for the research worker's new `screener` lane (202 + `run_id`,
  poll `GET /screener/runs/{id}`), persisted, cached per bar period, cancellable. `GET
  /screener/status`. 30m/4h are refused (Dhan has no such interval).
- **Watchlists**: owner-only CRUD under `/api/trading/watchlists` (CSRF on writes).
- **Indicators**: RSI, ADX (+DI/−DI), SMA, Bollinger, matching the frontend's formulas; `GET
  /api/trading/indicators/compute` (any EMA period, same window as the screener).
- **Instruments**: exchange/segment/multi-type/underlying/expiry/strike/option filters and
  name search server-side; `GET /api/trading/instruments/status`. Fix: an instrument row
  without a segment that disappears from the master is `missing_from_master`, not
  `segment_disabled`.
- **Candles**: `is_closed` on `GET /api/trading/candles`.
- **History queue**: `POST/GET /api/trading/candles/backfill` (validated against Dhan's
  intervals and segments), worked by the research worker's new `candle-backfill` lane one
  request at a time under the shared Dhan rate limit, fetching only missing bars. The
  `dhan-universe-backfill` job now reads `DHAN_UNIVERSE_BACKFILL*` (new
  `DHAN_UNIVERSE_BACKFILL_TIMEFRAMES`, default `1d`).
- Migration 0029: index `(timeframe, ts DESC) WHERE NOT is_gap` on `trading.market_candles`,
  built CONCURRENTLY. New setting `SCREENER_RUN_TIMEOUT_SECONDS` (300).

## Unreleased: Dhan instrument master fixes (market-data part 1)

- **Instruments now load without waiting for 08:11 IST.** At startup the scheduler runs
  `dhan-refresh-instruments` at once when no refresh succeeded within
  `DHAN_INSTRUMENT_MAX_AGE_HOURS` (80). The job is registered whenever `DHAN_CLIENT_ID` is set:
  the master is a public file and needs no Dhan session. Its timeout is raised to
  `DHAN_INSTRUMENT_SYNC_TIMEOUT_SECONDS` (1800).
- **Tick sizes were 100x too large:** the master's `TICK_SIZE` is in paise (`5.0000` = ₹0.05).
  Every Dhan instrument's `tick_size` is corrected on the next refresh.
- Normalized master fields on `trading.instruments` (migration 0028): `trading_symbol`
  (`INFY`, `NIFTY-Nov2026-25500-CE`), `display_name`, `name`, `isin`, `series`,
  `security_type`, `underlying_security_id`, `inactive_reason`, plus search/derivative indexes.
- Only `DHAN_INSTRUMENT_SEGMENTS` are kept (default NSE_EQ, BSE_EQ, IDX_I, NSE_FNO, BSE_FNO).
  Contracts past expiry are stored inactive (`expired`); rows missing from the master are
  deactivated (`missing_from_master` / `segment_disabled`), never deleted.
- Every refresh is recorded in `dhan.instrument_sync_runs` (rows read, skipped, duplicates,
  upserted, expired, deactivated, per segment, error); one refresh at a time (advisory lock).
- Migration 0028 also creates the (still unused) watchlist, candle-backfill and screener
  tables for the follow-up parts. `DHAN_UNIVERSE_BACKFILL*` settings are accepted but no job
  reads them yet.

## Unreleased: admin password reset

- `python -m app.auth.reset_password --email …` resets an existing, active admin's password in
  place (same UUID, role, data): Argon2id hash, every open session revoked, an
  `admin_password_reset` audit event, one transaction (nothing changes on error). Prompts
  twice without echo, or `--stdin`; never logs the password. Operator action only, not run by
  deploys ([docs/02-auth-and-finance.md](docs/02-auth-and-finance.md)).
- The user row is locked with `FOR UPDATE OF users`: a plain `FOR UPDATE` on `User` (whose
  `role` is a joined eager load) failed with "FOR UPDATE cannot be applied to the nullable side
  of an outer join".

## Unreleased: V1.6.4 watchdog health summary

- `GET /api/v1/ingest/health_summary` (collector, guard, service roles) for the Aureon V1.6.4
  Windows watchdog, with V1.6.4's exact response contract; missing records are `null` (never a
  default healthy state), a database failure is 503, `?detail=true` adds diagnostics
  ([docs/34-aureon-v163.md](docs/34-aureon-v163.md)). The watchdog answered "HTTP 404" before.
- Tests: the unmodified V1.6.4 watchdog (`tests/fixtures/aureon_v164`) polls the endpoint
  over HTTP and judges RUNNING / DEGRADED / PAUSED / FAILED from it.

## Unreleased: Aureon V1.6.3 database API and workers

The Assembler serves the V1.6.3 Windows box (`STORE_MODE=api`) and runs V1.6.3's Linux-side
work itself ([docs/34-aureon-v163.md](docs/34-aureon-v163.md)). No MT5 access or order execution
on the Assembler; no strategy change.

### Added

- Schema `aureon` (migration `0027`, additive, IF NOT EXISTS, grants mirrored, downgrade refuses
  while it holds data): V1.6.3 tables 001-004 + resumable review phases, stored report files,
  `mt5_deals.server`, queue/lookup indexes.
- `/api/v1/ingest/*` (collector, guard, service), the V1.6.3 reads, decisions, admin risk clear,
  admin review run, report files, `aureon/healthz|readyz` — exact V1.6.3 paths, bodies,
  validation and status codes; role bearer tokens `AUREON_API_*_TOKEN` (constant-time, least
  privilege, rate-limited, body-limited, audited in `aureon.api_audit`; admin actions also in
  `audit.audit_events`); prod refuses weak or reused tokens; Cloudflare Access exempts exactly
  these machine routes.
- Scheduler tasks (`AUREON_WORKERS_ENABLED`): detector, scheduler state machine with durable
  backfill ack and gap `backfill_range` jobs, watchdog, Discord delivery of `aureon.alerts`,
  signal queue (fail closed on risk), nightly verify, Sunday review, weekend auto-replay with
  coverage, recovery jobs, deal history, matching, JSON/HTML/CSV reports.
- Strategy and matching code copied verbatim from V1.6.3 (`indicators`, `matcher`,
  `build_positions`, R3.0 rules).

### Fixed (vs V1.6.3's own server)

- Accepts four requests the V1.6.3 client sends and V1.6.3's server rejected: trade event
  `close_sent`, `status=open` with `exit_reason=null`, heartbeat `DEGRADED`/`FAILED`, bar source
  `backfill`.

### Tests

- `tests/test_aureon_unit.py`, `tests/test_aureon_db.py`, and
  `tests/test_aureon_client_compat.py`, which drives the unmodified V1.6.3 collector and guard
  against the Assembler over HTTP (MetaTrader5 faked).

## Unreleased: live deploy progress

Stage-by-stage progress of backend and frontend deploys on the Spasta Deploys and CI card
([docs/33-deploy-progress.md](docs/33-deploy-progress.md)).

### Added

- `devops.deployment_stages` + progress columns on `devops.deployments` (migration `0026`,
  additive, grants mirrored).
- `scripts/deploy.sh` reports `pulling`, `validating`, `building`, `migrating`, `restarting`,
  `health_checking`, `verifying` (the running api image carries the expected commit) and
  `rolling_back`; exit 3 = failed before anything changed. ASTRA-FRONTEND's deploy script does
  the same (companion PR).
- `scripts/ops/deploy-poll.sh` runs the deploy in the background and reports progress every few
  seconds into the running API (`python -m app.workers.deploy_progress`), plus a final report;
  missed reports (the API restarting) are healed by the next.
- `GET /api/v1/github/actions/monitor/deploys/{run_id}/progress` and `/logs` (admin, read-only);
  monitor rows gain `stage`, `stale`, `stages_completed`, `stages_total`, and their status comes
  from the recorded deploy (`success` only when health-verified, else `unverified`).
- Expected vs deployed commit and `commit_verified`; PR number from a recorded merge or the
  merge subject; stale detection (`DEVOPS_DEPLOY_STALE_SECONDS`).

## Unreleased: Dhan login survives a Spasta re-login

The Dhan API-key login kept its one-time pending state under the Spasta session id, so when the
admin had to sign in to Spasta again after Dhan's redirect (a new session), `POST
/api/v1/dhan/auth/consume` answered `409 no_pending_login` (docs/11-dhan.md).

### Fixed

- **One-time login handoff bound to the admin, not the session**
  (`app/services/dhan_login_handoff.py`): `/start` creates a random 256-bit state, stored in
  Redis only as a hash (10 min) and given to the browser as an HttpOnly, Secure,
  `SameSite=Lax` cookie scoped to `/api/v1/dhan/auth`. `/callback` keeps Dhan's tokenId
  server-side (Fernet-encrypted, first callback wins) and redirects with `?dhan_login=ready`;
  the tokenId is no longer put in a URL. `/consume` (still admin + CSRF) claims it atomically
  and once (one Lua script) for the same user only.
- Specific refusals: `dhan_login_other_user` (403, the login stays for its owner),
  `no_pending_login`, `login_expired`, `login_already_used`, `login_not_returned`,
  `duplicate_callback`, `token_mismatch`; `dhan_unavailable` keeps the login so it can be
  retried (`retry: true`).
- The log scrubber redacts `tokenId=`, `consentAppId=` and similar one-time ids in any URL:
  httpx logged the server's own exchange call to Dhan with the tokenId.

Unchanged: client id check, Profile API verification, encrypted session storage, audit events.

### Files

`app/services/dhan_login_handoff.py` (new), `app/api/v1/dhan_auth.py`, `app/core/logging.py`,
`docs/11-dhan.md`, `tests/test_dhan_auth_db.py`, `tests/test_dhan_auth.py`.

## Unreleased: DevOps monitoring for ASTRA-FRONTEND

Verified repository, PR, build, deployment, runtime and notification data for the DevOps
dashboard ([docs/32-devops-monitoring.md](docs/32-devops-monitoring.md)). No trading, risk or
strategy code changed; no live-trading path added.

### Added

- **`devops` schema** (migration `0025`, additive): `repo_events`, `deployments`, `services`,
  `service_snapshots`, `events`, `notification_prefs`, `notification_reads`. Builds reuse
  `github.workflow_runs` / `workflow_jobs`.
- **GitHub activity**: `pull_request`, `deployment`, `deployment_status` webhooks are
  normalized (dedup keys shared with the backfill); workflow runs emit `build.*` transitions
  from the webhook worker and `github_actions_sync`; `devops_backfill` job after outages,
  stopping on a rate limit.
- **Server deploys**: `deploy.sh` records phase timestamps, a failure reason and `health_ok`
  only after its readiness gate; `deploy-poll.sh` passes them and the exit code to
  `deploy_record`, which writes `devops.deployments` (succeeded only when health-verified;
  unverified, rolled back, failed otherwise). Images carry their commit as the OCI revision.
- **Runtime collector**: `scripts/ops/runtime-collect.sh` + systemd timer on the host, piping
  `aureon.runtime/v1` reports into `python -m app.workers.runtime_record`; no Docker access
  for the API.
- **Read API** `/api/v1/devops/{overview,repositories,events,builds,deployments,services,feed}`,
  **SSE** `/api/v1/devops/stream` with `Last-Event-ID` replay, **notifications** with
  per-user unread counts, mark-read, preferences, repository subscriptions, failures-only.
- Separate PR / CI / deployment / runtime status vocabularies with `UNKNOWN`.
- `devops_purge` retention job.

### Changed

- The Dhan connection response model is named `DhanConnectionOut` (OpenAPI schema title only;
  the JSON is unchanged), so GitHub's `ConnectionOut` keeps its name in generated clients.
- UI manifest: read-only `GET /api/v1/devops/*` is not floored to `hidden` by the generic
  "deploy" rule.
- `deploy/sql/roles.sql` grants the new `devops` schema like the other app schemas.

### Files

`app/models/devops.py`, `alembic/versions/20261108_0025_devops_monitoring.py`,
`app/services/devops.py`, `app/services/devops_read.py`, `app/schemas/devops.py`,
`app/api/v1/devops.py`, `app/workers/runtime_record.py`, `app/workers/deploy_record.py`,
`app/workers/scheduler.py`, `app/services/github_webhooks.py`, `app/services/github_actions.py`,
`app/core/config.py`, `app/api/ui.py`, `app/api/router.py`, `app/api/v1/dhan_auth.py`,
`app/models/__init__.py`, `scripts/deploy.sh`, `scripts/ops/deploy-poll.sh`,
`scripts/ops/runtime-collect.sh`, `deploy/systemd/aureon-runtime-collect.{service,timer}`,
`deploy/sql/roles.sql`, `Dockerfile`, `compose.yaml`, `.env.example`, docs, tests
(`tests/test_devops_unit.py`, `tests/test_devops_db.py`, `tests/test_route_auth.py`,
`tests/test_db_roles.py`).

## V1.6.1: concurrency, credential and deployment hardening

The six V1.6.1 items (A1–A6), mapped to this repository's real components. Full mapping,
verdicts, compatibility notes and the bot coordination list: [docs/31-v1.6.1-hardening.md](docs/31-v1.6.1-hardening.md).
No trading strategy, live-trading path or database table changed.

### Fixed

- **A1 kill switch (`PUT /api/trading/accounts/{id}/risk-policy`).** An omitted `kill_switch`
  no longer releases an engaged switch; the policy row is locked for the update; optional
  `expected_updated_at` (409 `stale_policy`); releasing an engaged switch requires it (409
  `kill_switch_release_needs_version`); concurrent first PUTs answer 409 instead of 500. The
  account-mode change locks the account row.
- **A2 MT5 ingest token.** Must not reuse `MT5_STATUS_TOKEN`, `SECRET_KEY`,
  `GITHUB_WEBHOOK_SECRET`, `GITHUB_TOKEN` or `SETTINGS_MASTER_KEY`, and must be ≥ 32 chars,
  checked at prod startup, per request (503 `ingest_misconfigured`, fail closed), on managed
  settings writes (422) and in the settings test.
- **A3 deploy readiness.** `scripts/deploy.sh` promotes only on HTTP 200 + `status: ready` +
  every check ok, twice in a row; exit 2 when the rollback is unhealthy; `deploy-poll.sh`
  records a rollback only when it was healthy.
- **A4 migrations.** `python -m app.workers.migrate --check` (at_head 0 / pending 3 /
  diverged 4 / unreachable 1) from the real version table; `migrate` verifies head after
  upgrading; `deploy.sh` gates on it. Migration `0024` fixed: its constraint name was
  double-prefixed by the naming convention and `upgrade head` failed on every database.
  Migration `0023`'s downgrade fixed: it restored the constraint under a name `0020`'s
  downgrade could not find, so `downgrade base` and the rollback drill failed.
- **A5 paper intents.** The scheduler locks each intent (`FOR UPDATE SKIP LOCKED`) and can no
  longer overwrite a cancel; an explicit transition table (`paper.transition`, 409
  `invalid_transition`); compare-and-set on `status` via the SQLAlchemy version column (409
  `conflict`); optional `expected_status` on cancel/approve (409 `status_mismatch`).
- **A6 alerts.** Fenced delivery leases instead of claim-then-send: a send cancelled by the
  scheduler timeout or lost in a crash is retried on the next run instead of being silenced
  for `ALERTS_DEDUP_MINUTES`; stale workers cannot commit or release a newer attempt.

### Files changed

| File | Item |
|---|---|
| `app/api/v1/trading.py` | A1 (risk-policy PUT, mode-change row lock) |
| `app/schemas/trading.py` | A1 (`kill_switch` optional, `expected_updated_at`) |
| `app/api/v1/mt5_push.py` | A2 |
| `app/core/prod_checks.py` | A2 (shared token checks) |
| `app/services/app_settings.py` | A2 (managed-settings write + test) |
| `scripts/deploy.sh` | A3, A4 |
| `scripts/ops/deploy-poll.sh` | A3 |
| `app/workers/migrate.py` | A4 (`--check`, post-upgrade verification) |
| `alembic/versions/20261105_0024_dhan_connections.py` | A4 (constraint-name fix, no schema change) |
| `alembic/versions/20261104_0023_direct_ai_providers.py` | A4 (downgrade constraint name, no schema change) |
| `app/services/paper.py` | A5 (transition table, scheduler locking) |
| `app/api/v1/paper.py` | A5 (`expected_status`, 409 mapping) |
| `app/models/trading.py` | A5 (`status` as version column, no schema change) |
| `app/services/alerts.py` | A6 |
| `docs/31-v1.6.1-hardening.md`, `docs/deploy-automation.md`, `README.md`, `CHANGELOG.md` | docs |
| `tests/test_v161_unit.py`, `tests/test_v161_mt5_token_unit.py`, `tests/test_v161_deploy_scripts.py`, `tests/test_v161_db.py` | regression tests |

### Compatibility

One documented API change: releasing an engaged kill switch needs `expected_updated_at`
(copy `updated_at` from GET). Everything else is additive or tightens a misconfiguration.
