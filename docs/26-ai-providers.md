# 26 — AI providers: Claude, plus Gemini and OpenAI for text

**Status:** implemented (migrations `0030`, `0039`). Claude (the Anthropic API) is Aureon's main
model: agents, tools, reports, research and voice use it. **Owner decision 2026-12-22**
([decisions.md](decisions.md), D-48-1): Gemini and OpenAI are added as **text-only chat
providers** (no tools, no attachments in this version), for Compare mode and chat. Ollama and
OpenRouter stay removed. Agents, tools and data stay on this server.

Outbound AI traffic is HTTPS to three hosts, each from exactly one module:

| Host | Module | What |
|---|---|---|
| `api.anthropic.com` | `app/ai/gateway.py` (the only `anthropic` SDK user) | everything Claude |
| `generativelanguage.googleapis.com` | `app/ai/providers/gemini.py` (httpx, no SDK) | Gemini chat, model list |
| `api.openai.com` | `app/ai/providers/openai.py` (httpx, no SDK) | GPT chat, model list |

`tests/test_ai_gateway.py` fails if any other module names one of these hosts or imports an
AI SDK (`anthropic` outside the gateway; `openai`, `google.genai`, `google.generativeai`
anywhere). Egress allowlist: [egress.md](egress.md).

### Gemini and OpenAI (app/ai/providers/)

- **Keys:** `GEMINI_API_KEY`, `OPENAI_API_KEY` (secrets, /settings → AI, re-auth to change; never
  logged or returned). Unset = that provider is shown as not configured, never simulated.
- **Models are never invented.** `GET /api/ai/providers` lists what each provider's models
  endpoint reports (Gemini `GET /v1beta/models`, models supporting `generateContent`; OpenAI
  `GET /v1/models`), cached `AI_PROVIDER_MODELS_TTL_SECONDS` (600), **and** only models with a
  price. There are **no built-in Gemini or OpenAI prices**: the owner adds them to
  `AI_MODEL_PRICES`, by plain id or as `"google:<id>"` / `"openai:<id>"`. An unpriced model is
  never called.
- **Every call** follows the Claude rules: price check, redaction of the system prompt and
  user turns, worst-case reservation against the monthly and `chat` caps, streaming
  (Gemini `:streamGenerateContent?alt=sse`, key in the `x-goog-api-key` header; OpenAI
  `/v1/chat/completions` with `stream_options.include_usage`), retries with backoff on
  connection errors, 408/409/429/5xx **only before the first byte** (never after partial
  output), `AI_TIMEOUT_SECONDS` for the whole call, then settlement with the reported usage
  (input, cached input, output; Gemini thinking tokens count as output). A stream that ends
  without usage, or a cancelled call, keeps its reserved worst case.
- **Errors** carry fixed text: `provider_not_configured`, `model_not_priced`, `budget_exceeded`,
  `rate_limited`, `timeout`, `ai_auth_failed`, `upstream_error`, `bad_request`, `unreachable`,
  `refused` (Gemini safety block, OpenAI refusal / content filter). Provider bodies are never
  logged or returned.
- **History** for these providers is replayed as plain text turns (the user's words with the
  date stamp and workspace summary, and the visible answers). A conversation keeps the
  provider it started with.

## Layout (`app/ai/`)

| Module | Role |
|---|---|
| `gateway.py` | the only SDK user: redaction, budget reservation, caching, streaming, retries, usage log |
| `redact.py` | strips names, emails, phones, addresses, account/client ids, PAN/Aadhaar/IFSC/cards, keys and tokens |
| `budget.py` | monthly + per-budget caps (Asia/Kolkata month), reserved before every call |
| `pricing.py` | cost of a call from its tokens (input, output, cache read, cache write) |
| `tools/` | the tool registry; investment, business and Spasta tools |
| `loop.py` | the agent loop (max `AI_MAX_STEPS`) |
| `approvals.py` | write requests: file, approve/reject, backend-only execution |
| `risk.py` | hard limits on proposed trades |
| `agents.py` | agents, their fixed system prompts, budgets, the router prompt |
| `chat.py` | conversations: replay, persistence, one turn |
| `reports.py` | the scheduled daily report and weekly review |
| `voice.py` | voice navigation's model fallback over the gateway |
| `providers/` | Gemini and OpenAI text gateways (`base.py`, `gemini.py`, `openai.py`) and the model catalog |
| `turns.py` | running chat turns by `turn_id`, for cancel |
| `assist.py` | text correction and task/note extraction on the fast model |

## Settings (/settings → AI, or `.env`)

| Key | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | unset | Console API key. Unset = every AI feature is off. Never logged or returned. |
| `AI_MODEL_MAIN` | `claude-opus-5-5` | every agent's model |
| `AI_MODEL_ROUTER` | `claude-haiku-5-5` | picks the agent when a chat names none; voice fallback. Empty = off |
| `AI_EFFORT` | `medium` | thinking effort (Opus 5.5 always thinks; effort is the control) |
| `AI_MONTHLY_BUDGET_USD` | `100` | cap on all spend this month |
| `AI_AGENT_BUDGETS_USD` | investments 40, business 30, chat 20, reserve 10 | caps per budget |
| `AI_MODEL_PRICES` | `{}` | extra/override prices; a model without a price is never called. The only source of Gemini / OpenAI prices |
| `AI_MODEL_FAST` | empty (= `AI_MODEL_ROUTER`) | model for `/correct` and `/extract` |
| `GEMINI_API_KEY`, `OPENAI_API_KEY` | unset | text-only chat providers (above) |
| `AI_PROVIDER_MODELS_TTL_SECONDS` | `600` | how long a provider's model list is reused |
| `AI_ASSIST_REQUESTS_PER_MINUTE` | `30` | `/correct` + `/extract` per user per minute |
| `AI_MAX_STEPS` | `8` | model calls per turn |
| `AI_TOOL_RESULT_MAX_TOKENS` | `2000` | each tool result is cut to about this |
| `AI_TRADE_MAX_LOSS_INR` / `_MAX_ORDER_INR` / `_MAX_PER_DAY` | 2000 / 100000 / 3 | propose_trade limits |
| `AI_DAILY_REPORT_CRON` / `AI_WEEKLY_REVIEW_CRON` | `30 8 * * *` / `0 10 * * 0` (IST) | reports; empty = off |

Built-in prices (USD per million tokens, input / output / cache read; cache write = 1.25 ×
input): Opus 5.5 4 / 20 / 0.20, Sonnet 5.5 2 / 10 / 0.20, Haiku 5.5 0.10 / 0.50 / 0.01
(0.50 / 2.50 above 100K prompt tokens).

## Every call (gateway)

1. The model must be priced, or nothing is sent.
2. Redaction of the system prompt, user text and tool results. Claude's own earlier turns are
   replayed byte-for-byte (they came from redacted input, and their thinking blocks must not
   change).
3. The worst-case cost (whole prompt at the cache-write rate + `max_tokens` output) is reserved
   in `ai.usage` under a Postgres advisory lock; if it could cross the monthly cap or the
   call's budget cap, the call is refused (`budget_exceeded`, HTTP 402 / SSE error).
4. Streaming request with `cache_control` on the last tool and on the system prompt (both fixed
   text) plus automatic caching of the conversation, `output_config.effort`, no sampling
   parameters. No server-side fallback to another model: the answer comes from a priced,
   allowed model or not at all.
5. SDK retries with backoff on connection errors, 408/409/429, 5xx (`AI_MAX_RETRIES`); the
   whole call is bounded by `AI_TIMEOUT_SECONDS`.
6. The reservation is settled: agent, model, input/output/cache tokens, USD cost, latency,
   request id, stop reason. Never content. A refusal is recorded and returned as `refused`.

## Agents and tools

Agents: `investments`, `business`, `general` (chat budget), `report` (reserve budget, read
tools only). Tools:

| Tool | Kind | Agents | Source |
|---|---|---|---|
| get_portfolio_summary, get_positions | read | investments, report | latest position snapshots (no broker call) |
| get_dhan_screener_results | read | investments, report | latest finished screener run |
| get_mt5_bot_status, get_mt5_recent_signals | read | investments, report | the Aureon bot's own tables (read-only) |
| propose_trade | write | investments | risk limits → approval → PAPER intent |
| get_aquakart_sales_summary, get_aquakart_open_queries, get_pawsattva_summary, draft_aquakart_blog | read/write | business | **not connected**: hidden from Claude |
| suggest_todo, suggest_task, suggest_reminder, suggest_calendar_event, suggest_note | suggest | general, business, investments | a card in the chat; **the user saves it** in the app (never the server) |

### Attachments (photos, PDFs, spreadsheets)

`POST /api/ai/attachments` stores one file under `DATA_ROOT/ai-attachments/<user>/<uuid>`
(app/services/chat_attachments.py); `POST /chat` takes up to `AI_ATTACHMENTS_PER_MESSAGE` ids
in `attachments`, the caller's own only (another user's id is 404). The type is sniffed from
the bytes. Photos go to Claude as image blocks and PDFs as document blocks, **unredacted**
(the app says so); spreadsheets are converted at upload to a text table, capped at
`AI_ATTACHMENT_TABLE_MAX_CHARS`, and redacted like any text. Stored messages keep a reference
block, never the file; it is expanded from disk on every replay (same bytes, so the prompt
cache still matches). Files are removed after `AI_ATTACHMENT_KEEP_DAYS`. The budget
reservation counts an image as about 1,600 tokens and a PDF page as about 3,500, not by its
base64 size. Nothing new leaves the server: the files go only to api.anthropic.com.

### The workspace (todos, tasks, reminders, notes)

They live in the frontend's Supabase behind row-level security, and the backend has no key to
them. The app sends a short read-only summary with each chat message (`workspace` in
`POST /chat`: open todos, tasks with deadlines, upcoming reminders, recent note titles, at most
50 of each). `app/ai/workspace.py` validates and caps it (8000 characters) and adds it to the
message as a second text block, redacted like the rest; the readable message stays the user's
words. Claude adds items only through the `suggest_*` tools: the loop streams a `suggestion`
event, the app shows a card, and the item is saved by the browser, with the user's login,
only when the user confirms it.

Write tools never act: they file an `ai.approvals` row (`pending`, expires after
`AI_APPROVAL_TTL_HOURS`) and Claude is told "awaiting user approval". An admin approves with
CSRF and their password; the backend then runs the executor. `paper_trade` creates a PAPER
order intent through the paper engine (its own risk check and paper approval still apply);
LIVE trading stays disabled and Dhan stays read-only.

## API (`/api/ai`, signed-in sessions only)

| Route | Who | |
|---|---|---|
| `GET /providers` | any user | providers, their priced models, transcription ([48](48-ai-workspace-api.md)) |
| `POST /chat` | any user, CSRF, `AI_CHAT_REQUESTS_PER_MINUTE` | SSE: `meta`, `text`, `tool`, `approval`, `suggestion`, `done`, `cancelled`, `error`; `provider`, `model`, `tools`, `turn_id` ([48](48-ai-workspace-api.md)) |
| `POST /chat/{turn_id}/cancel` | owner, CSRF | stops a running turn; the partial answer is saved `cancelled` |
| `PATCH`, `DELETE /conversations/{id}`, `POST /conversations/{id}/fork` | owner, CSRF | rename / archive / model; delete; copy history up to a message |
| `POST /correct`, `POST /extract` | any user, CSRF, `AI_ASSIST_REQUESTS_PER_MINUTE` | fast-model correction and task / note extraction; nothing is written |
| `/artifacts*` | owner, CSRF on writes | versioned artifacts |
| `POST /attachments` | any user, CSRF | multipart `file`: photo (PNG/JPEG/WebP/GIF, 5 MB), PDF (100 pages), .xlsx/CSV/TSV; returns an id for `attachments` in `POST /chat` |
| `GET /conversations` (`q`, `archived`), `GET /conversations/{id}` | owner | readable messages only |
| `GET /approvals?status=pending` | admin | |
| `POST /approvals/{id}` `{action, password?}` | admin + CSRF; approve needs the password | executes on approve |
| `GET /usage` | admin | month-to-date total and per budget, remaining |

Admins can pause the `claude` agent from the agents page; chat then answers `ai_paused`.

## What changed for other features

- Research explanations (`/api/trading/*/explain`) use Claude (investments budget).
- Voice navigation's fallback uses `AI_MODEL_ROUTER`; the grammar still answers first.
- Coding agent and self-repair have no model (Ollama-only before): code tasks fail with that
  reason, repairs stay queued. Git ops are unaffected.
- `/api/health/ready` no longer checks Ollama; the integrations card has a `claude` section.
- The `refresh-model-inventory` job is paused on startup. Old tables (`ai.model_calls`,
  `ai.model_inventory`) are kept as history.
- Removed routes: `/api/chat`, `/api/models*`, `/api/conversations*`, `/api/v1/ai/usage`,
  `/api/v1/ai/route-check`. ASTRA-FRONTEND needs a follow-up to use `/api/ai/*`.
