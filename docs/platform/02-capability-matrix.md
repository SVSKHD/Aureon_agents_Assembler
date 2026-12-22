# 02 — Capability matrix, shared plugin matrix, future-agent mapping

## 1. Existing capability matrix (VERIFIED unless marked)
| Capability | Source | State | Reuse in framework |
|---|---|---|---|
| Durable task engine: leases, idempotency key + sha256 body digest, retries w/ backoff, `outcome_unknown`, pause/cancel, approval-gated steps, events | `app/orchestrator/tasks.py:17-110`, `task_store.py:169-310,544-618,631-756,759-821`, `app/models/orch.py:39-124` (migr. 0036) | built, worker **not deployed** (no compose service) | **Canonical workflow runtime** (04) |
| Action contract `ActionSpec(name, agent_id, input_model, idempotent, approval_required, scopes)` | `app/orchestrator/actions.py:43,55-83` | 3 actions, all `freefall.*` | Seed of the plugin contract (03) |
| Agent manifest (semver, capabilities, actions, scopes, role, adapter, constraints) | `app/orchestrator/registry.py:65-120,136-245,367` | code/env only; 7 placeholders | Agent catalogue (03 §2) |
| Heartbeat/liveness registry, runs, logs | `app/agents/registry.py:31,60,198`, `app/models/agents.py:35-100`, `/api/agents*` | live, ~25 specs | Runtime state source for Observatory |
| Cron scheduler (SKIP LOCKED, lease, backoff) | `app/workers/scheduler.py:557,594,785-872` | live, 33 code tasks (`TASKS`, VERIFIED by import) / 25 rows in prod | Cron **trigger** for workflows |
| Approval engine (policies, re-auth, artifact sha256 drift, hash-chained events, single use) | `app/services/approvals.py:145,159,311-379,457`, `app/models/approvals.py` | live | **Canonical approvals** |
| Claude gateway (pricing refusal, budget reservation/settle, caching, redaction) | `app/ai/gateway.py:~205-336`, `budget.py:59-78`, `pricing.py` | live | Only path for AI calls |
| Gemini/OpenAI providers via same usage store | `app/ai/providers/base.py:284-357` | live | Provider abstraction |
| AI tool registry (JSON-schema subset, read/write kinds, write→draft→approval) | `app/ai/tools/registry.py:86,109,158` | 21 tools | Wrapped as plugins |
| Artifacts with versions | `app/api/v1/ai_artifacts.py`, migr. 0039 | live | Workflow/plugin outputs |
| Backtest engine (next-bar-open fills, Decimal costs) | `app/agents/research/backtest.py:78-172` | live, no lease | Backtesting core (10) |
| Strategy registry + immutable versions + grid queue | `strategies.py:82`, `services/research.py:754-851`, `api/v1/trading.py:937-1072` | 2 strategies | Strategy plugins |
| Indicators (ema/sma/rsi/adx/atr/macd/bb/vwap/structure) | `app/agents/research/indicators.py:58-379` | live | Canonical indicator lib |
| Order-execution firewall | `tests/test_aureon_unit.py:332`, `tests/test_dhan_read_only.py`, `services/paper.py` | live | Extended to research plugins |
| SSRF-safe HTTPS fetch (allowlist, IP pinning) | `app/music/fetch.py` | live | Basis of `net.fetch` plugin |
| HMAC-signed URLs + safe storage | `app/music/jobs.py:57-79`, `app/music/storage.py` | live | Dataset/artifact download |
| GitHub client/ops/webhooks/actions, Claude PR review | `app/integrations/github/*`, `services/github*.py`, `services/claude_review.py` | live | GitHub/DevOps plugins |
| DevOps monitoring | `services/devops.py`, `actions_monitor.py`, `deploy_progress.py`, `incidents.py` | live | DevOps plugins |
| Chat attachments CSV/XLSX extraction | `services/chat_attachments.py:186` | live | Dataset ingestion parser seed |
| Discord notices | `integrations/discord.py`, `services/alerts.py` | live | Notification plugin |
| Encrypted runtime settings | `services/app_settings.py:1-15,106` | live | Plugin config |
| Frontend: client, stores, SSE, inbox, artifacts, GlassDialog, themes | see 09 | live | Astra Studio |

## 2. Shared plugin matrix (PROPOSED wrappers over existing code)
Plugin id = `<namespace>.<verb>`; `kind`: `det` deterministic, `io` external read, `write` side effect (approval), `ai` model call.

| Plugin | Kind | Wraps (existing) | Used by |
|---|---|---|---|
| `data.candles.load` | det | `services/research.py:79-104` | backtest, research, signals |
| `data.dataset.ingest_csv/xlsx` | det | new; parser seed `chat_attachments.py` | backtest, e-com, analytics |
| `ta.indicator.*` | det | `agents/research/indicators.py` | research, signals |
| `ta.detect.*` (patterns, BOS/CHoCH, S/R, regime) | det | new (Phase 7) | research |
| `research.backtest.run` | det | `backtest.py` + `run_backtest` | research |
| `research.walkforward/holdout` | det | new | research |
| `net.fetch` | io | `music/fetch.py` | e-com, flights, SEO, influencer |
| `net.browser.render` | io | new (sandbox + Chromium) | e-com, flights |
| `html.extract` | det | new (bs4/lxml) | e-com, SEO |
| `compare.rank` (normalize, dedupe, score, rank) | det | new | e-com, flights, influencer |
| `github.*` | io/write | `integrations/github`, `services/github_ops.py` (KIND_OPS approvals) | DevOps |
| `devops.*` | io | `services/devops*.py`, `actions_monitor.py` | DevOps |
| `notify.discord` | write | `integrations/discord.py` | all |
| `artifact.save` | write(low) | `api/v1/ai_artifacts.py` service | all |
| `approval.request` | control | `ApprovalGate.request` | all |
| `ai.claude.complete` | ai | `ClaudeGateway.call` | builder, reviews |
| `ai.classify/summarize/extract` | ai | gateway | review steps (replaceable, see 06) |
| `schedule.cron` | control | `workers/scheduler.py` | all |
| Existing AI tools (21) | io/write | `ai/tools/registry.py` | chat, workflows |
| Existing scheduler TASKS (33) | det/io | `workers/scheduler.py:557` | cron workflows |

## 3. Future agents → reusable capabilities (mapping only; not built in Phase 1)
| Agent | Exists today (VERIFIED) | Shared plugins | New specific plugins |
|---|---|---|---|
| E-commerce comparison | nothing (no bs4/playwright) | net.fetch, net.browser.render, html.extract, compare.rank, artifact.save | product schema normaliser, price history |
| Flight comparison | nothing | same + `schedule.cron` | fare normaliser, itinerary model (ToS review needed) |
| Gmail research & drafts | no Gmail/SMTP/IMAP in repo | ai.summarize, approval.request, artifact.save | gmail.search/read/draft (draft = write → approval; never auto-send) |
| Influencer discovery | nothing | net.fetch, compare.rank | platform metric adapters |
| SEO research | nothing in repo (external OpenSEO stack runs on host) | net.fetch, html.extract, compare.rank | serp/keyword adapters, crawl adapter |
| Social analytics | nothing (Instagram lives in Aquakart backend, outside repo) | data.dataset.*, ta-style time-series stats | platform insight adapters |
| Aquakart automation | registry placeholder `orchestrator/registry.py:238`; music API consumer `music/scopes.py:22`; Aquakart backend outside repo | approval.request, artifact.save, notify | aquakart.* REST adapter (writes approval-gated) |
| GitHub/DevOps | extensive (§1) | github.*, devops.*, notify | — mostly wrapping |

**Common Python capability core** (INFERRED from the table): safe fetch + browser render, HTML/JSON extraction,
schema normalisation, dedupe/rank/score, time-series stats, tabular ingest, scheduling, artifact output,
approval-gated writes, notification. These are the Phase 2–3 plugin priorities after research.
