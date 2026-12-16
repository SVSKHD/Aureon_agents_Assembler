# 40 — Orchestration audit (Phase 1)

Status: audit of the existing Aureon Agents Assembler as of branch
`claude/optimistic-babbage-7cmad5` (base `bfc8b72`). Read-only: this document changes no code.
Its purpose is to decide what is reused, what is extended and what is new for the central
orchestration platform. Progress lives in `AUREON_ASSEMBLER_PROGRESS.md`.

Scope rule from the brief: reuse working functionality, do not rewrite existing services, do not
break current production APIs. Freefall lives in its own repository and was not touched.

## Summary

- The platform is a FastAPI modular monolith (`app/`, about 67k lines of Python), PostgreSQL
  (migrations `alembic/versions/0001`–`0035`, schemas `core`, `agents`, `ai`, and others),
  Redis, and Docker Compose services. The API mounts about 35 routers under `/api`.
- Most of the requested "agents" already exist as **internal** agents: Claude chat, imaging,
  coding, scheduler, research, trading (Dhan, MT5, paper). They are not yet exposed through a
  common contract.
- **Not present:** Freefall, Voice Studio, Sound Studio, Email, Calendar, Browser, Social Media,
  Aquakart (no code or config for any of them), an OIDC issuer, a JWKS endpoint for Aureon's
  own tokens, MCP servers, a general persistent task engine, and speech-to-text or
  text-to-speech providers.
- **Gemini is not a live provider.** `docs/26-ai-providers.md` and `docs/03`, `docs/25`, `docs/30`
  record that Gemini, OpenRouter and Ollama were removed on 2026-11-12. The stack is Claude-only
  (`app/ai/gateway.py`). `app/models/ai.py` still lists `gemini` in a CHECK constraint, and
  nothing calls it. The brief's "existing Gemini provider architecture" therefore refers to
  code that no longer exists. This work routes reasoning through the Claude gateway. Restoring
  Gemini would contradict a recorded decision, so it needs an explicit owner decision.

## Area-by-area findings

| # | Area | Existing implementation | Status | Gap / decision |
|---|---|---|---|---|
| 1 | Authentication | `app/auth/` (`service.py`, `security.py`, `deps.py`, `bootstrap.py`, `rate_limit.py`). Cookie sessions: random 256-bit token, SHA-256 hash stored in `core.sessions`, Argon2id passwords, double-submit CSRF = HMAC(SECRET_KEY, session token). | Working, production | No OIDC, no bearer tokens for users. Reuse it as the identity source. |
| 1b | Service bearer tokens | `KRATOS_AI_TOKEN` (`app/api/v1/kratos_ai.py`), `MT5_INGEST_TOKEN`, `MT5_RECORDS_TOKEN`, role tokens (`aureon_v163.py`). Each is a single-purpose secret that must differ from all others. | Working | Pattern to copy for the Freefall service credential. No general service-credential table. |
| 1c | Cloudflare Access JWT | `app/core/cf_access.py`: RS256 verified against the team JWKS, `kid` lookup, audience and issuer checked. | Working, optional | A verifier pattern to reuse. It verifies someone else's tokens; Aureon does not issue JWTs today. |
| 2 | User management | `core.users` (`email`, `password_hash`, `role_id`, `is_active`), `core.roles` (`admin`, `user`), `core.sessions`, `core.audit_events` (append-only). Bootstrap via `scripts/bootstrap_admin.py`, reset via `app/auth/reset_password.py`. | Working | Admin/user only. No per-agent or per-device grants. |
| 3 | API routes | `app/api/router.py` mounts `/api/*` routers, including `agents`, `approvals`, `code`, `live`, `kratos_ai`, `mt5_*`, `github*`, `ai`, `voice`, `devops`, `repairs`, `reviews`. Route security is tested in `tests/test_route_auth.py`. | Working | New routes go under `/api/v1/orchestrator/…` so no existing path changes. |
| 4 | Agent architecture | `app/agents/` package: `registry.py` (AgentRegistry, Heartbeat), `trading/` (Dhan, MT5, paper), `research/`, `coding/`, `imaging/`. Process heartbeats go to `agents.agents`; runs go to `agents.agent_runs`; logs go to `agents.agent_logs`. | Working | Heartbeats only cover in-cluster processes. There is no common manifest (capabilities, actions, permissions, endpoint). Phase 3 adds one. |
| 5 | Gemini integration | Removed 2026-11-12 (see above). Only a `gemini` enum value remains in `ai.model_inventory`/`ai.usage` constraints. | Removed | Decision required (see progress file). |
| 6 | AI provider routing | `app/ai/gateway.py` is the only module that imports `anthropic`. It enforces pricing, redaction, worst-case budget reservation, retries, timeouts and usage settlement. Budgets per agent (`AI_AGENT_BUDGETS_USD`: investments, business, chat, reserve, kratos). `app/ai/agents.py` maps agents to budgets. | Working | Claude is the reasoning layer; it is also the layer the orchestrator routes through (Phase 6 notes). |
| 7 | Redis | `app.state.redis` (`REDIS_URL`). Used by the live hub (pub/sub), Dhan feed demand, the rate limiter (`app/agents/trading/ratelimit.py`, Lua), settings change notifications, and UI schema announcements. | Working | No revocation or replay store yet. Phase 2 adds one that uses Redis when it is present. |
| 8 | Task management | Several domain-specific queues, not one engine: `agents.code_tasks`, `agents.code_git_ops`, `repairs` (incidents and repair tasks), `approvals`, `reviews`, image jobs (`imaging`), `agents.scheduled_jobs`. | Working but fragmented | No general task with dependencies, parallel or sequential workflows, delegation, or a cross-agent history. Phase 4 deferred (see progress file). |
| 9 | Scheduler | `app/workers/scheduler.py` (`TASKS` dict, about 30 named tasks), `agents.scheduled_jobs`, Postgres `FOR UPDATE SKIP LOCKED` leases, retries with backoff, per-job timeouts, IST cron. `app/aureon/scheduler.py` is the V1.6.3 port. | Working, production | Recurring and retried tasks already exist. They are code-defined, not user-defined. |
| 10 | WebSocket | `app/api/v1/live.py` + `app/services/live_hub.py`: browser WebSocket `/api/trading/live/ws` with cookie auth, Origin check, snapshots, backpressure, close codes. `app/agents/trading/dhan/feed.py` is the Dhan client. `app/services/approval_stream.py` and SSE in `app/api/v1/ai.py` cover chat. | Working | No WebSocket for agent-event streaming yet. Freefall events are read over SSE from its API (Phase 5). |
| 11 | MCP | None. The Claude CLI runs with `--strict-mcp-config` and no MCP servers (`app/core/config.py`, `tests/test_claude_review_unit.py`). | Absent | Adapter kind `mcp` is declared in the registry with no probe. MCP server integration is future work. |
| 12 | Docker services | `compose.yaml`: redis, api, scheduler, imaging-worker, dhan-feed, market-live, research-worker, coding-worker, github-webhook-worker, docker-proxy (Tecnativa, GET only), migrate, mount checks, aureon, aureon-docker, private-ai. | Working | Freefall will be a separately deployed service. Only `FREEFALL_BASE_URL` is needed here. |
| 13 | Coding agents | `app/agents/coding/` (worktrees, patch checks, allowlisted test commands), `app/services/coding*.py`, `coding-worker`. Admin-only. Documented in `docs/05-agents.md`. | Working | Maps to the registry's "Coding Agent" row. Async by design, which fits "fix this project while we continue talking". |
| 14 | Imaging agents | `app/agents/imaging/generator.py` (local command via `IMAGE_AGENT_COMMAND`), `imaging-worker`, `app/api/v1/images.py`, `docs/04-imaging.md`, `docs/image-agent.md`. | Working | Maps to the "Imaging Agent" row. Not a Voice Studio or Sound Studio. |
| 15 | Trading agents | Dhan (`app/agents/trading/dhan/`), MT5 bot (`app/agents/trading/mt5/`), paper trading, research (`app/agents/research/`: screener, signals, backtests, KRATOS AI), live market. | Working, read-only for live orders | Maps to "Trading Agent" and "Research Agent". Trading execution stays behind approvals. |
| 16 | Voice | `app/ai/voice.py` + `app/integrations/voice.py` + `app/api/v1/voice.py`: navigation intents from a transcript (grammar first, then a small Claude call). No speech-to-text, no text-to-speech, no streaming audio. | Partial (navigation only) | Voice Gateway interfaces are new (Phase 6). No models are downloaded. |
| 17 | Sound Studio | None. | Absent | Interfaces plus commercial-license validation (Phase 6). |
| 18 | SPASTA integration | Cookie auth shared with the SPASTA frontend; `app/api/v1/finance.py` (Spasta finance tables, per-user scoped), GitHub links to Spasta tasks, `deploy/nginx/spasta-*.conf`, Cloudflare Tunnel, CORS. | Working | Versioned orchestration contracts are deferred (Phase 8). The frontend is not modified. |
| 19 | Token usage | `ai.usage` (one row per Claude call: tokens, cost, latency, agent, budget, outcome, never content), `app/ai/budget.py` (monthly and per-agent caps, Asia/Kolkata calendar), `app/ai/pricing.py`, `app/api/v1/ai.py` usage endpoints, `model_calls` (`app/models/model_calls.py`, local/route metadata). | Working | No requests-per-minute, daily-request or per-user breakdown yet (Phase 7 deferred). |
| 20 | Logging and monitoring | structlog (`app/core/logging.py`) with secret redaction, request IDs (`app/core/middleware.py`), `core.audit_events`, approval event hash chain (`app/services/approvals.py`), `/api/system/status`, heartbeat file health check (`app/workers/healthcheck.py`), incidents and self-repair (`app/services/incidents.py`, `repairs.py`), Discord alerts. | Working, production | The new orchestrator writes to `core.audit_events` for token and device actions. |

## Existing security controls the new code must keep

- Every state-changing cookie route needs CSRF (`app/auth/deps.py: require_csrf`) and writes an
  audit row.
- Machine tokens: single purpose, distinct from every other credential, at least 32 characters,
  and the route is off (503) while unset (`docs/39-kratos-ai-gateway.md`).
- Secrets are wrapped in `SecretStr`, redacted in logs (`app/core/logging.py`,
  `app/integrations/github/redact.py`) and never sent to an LLM (`app/ai/redact.py`).
- `app/core/prod_checks.py` refuses to start a production process with weak or placeholder
  secrets. New secrets must be added to that check.
- Route-auth tests (`tests/test_route_auth.py`) enumerate routes. New routes must pass them.

## Gaps this work addresses, and what is deferred

| Phase | Decision |
|---|---|
| 2 Identity contract | Implemented as a narrow extension: Aureon-signed EdDSA access tokens for agents and devices, a JWKS document, scopes, revocation and replay protection. Users are still authenticated by their existing session. No second password system. OIDC discovery is documented as a future integration with an external IdP, not built. |
| 3 Registry | Implemented: a typed manifest plus adapters over REST, internal state, and declared-only WebSocket and MCP. |
| 4 Task engine | **Deferred.** Needs a new persistent table, a worker and a state machine. It is larger than a single reviewed phase, and a wrong design here would be costly to undo. See the progress file. |
| 5 Freefall | Implemented: a typed client for the proposed contract, a mock server that is labelled as a mock, and contract tests. |
| 6 Voice and Sound | Provider interfaces and licence validation only. No models or services. |
| 7 Quota | **Deferred.** The Gemini decision blocks the provider-routing part. The usage data exists in `ai.usage`. |
| 8 SPASTA API | **Deferred.** The brief asks for contracts only. They are better written once the registry and tasks have stable shapes. |
| 9 Security and regression | Tests for each implemented phase, plus the full existing suite. |
