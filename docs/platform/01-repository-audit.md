# 01 — Repository audit (Phase 1, final)

Re-verified 2026-12-22 against the live server. Supersedes `/home/svskhd8/aureon-dynamic-agents/PHASE0_AUDIT.md`.
Labels per 00-README. **Local validation** = tests on throwaway containers / worktrees; **production validation** = observed
on the running server. Nothing was deployed, pushed, migrated or activated.

## 1. Repository & deployment state (VERIFIED)
| Item | Finding |
|---|---|
| Backend | `SVSKHD/Aureon_agents_Assembler`, `/opt/private-ai/aureon` → symlink `/srv/projects/Aureon_agents_Assembler`, `main` @ 01ee9ae = origin; untracked: two `compose.override.yaml.bak-*`, `docs/kratos-v2-handover/`, `scripts/ops/deploy-poll.sh.dev01.backup` |
| Backend migration head (prod DB) | **0039** (`public.aureon_alembic_version`) |
| Frontend | `SVSKHD/ASTRA-FRONTEND`; live checkout `/srv/projects/ASTRA-FRONTEND-dev02` on `dev02` @ f12afea = origin (worktree of `/srv/projects/ASTRA-FRONTEND`, which itself is on retired `dev01` @ def1978) |
| Worktrees created by Phase 1 | backend `/home/svskhd8/work/aureon-phase1-docs` (`docs/dynamic-agents-phase1`), `/home/svskhd8/work/aureon-phase1-stab` (`fix/phase1-stabilization`); frontend `/home/svskhd8/work/astra-phase1-integrity` (`fix/phase1-integrity`) |
| Stray worktree (not ours) | `/tmp/tmp.L9KTSvp5Fb/aureon` on `fix/dev02-production-deploy` @ bfc8b72 (old base, unmerged) — owner to decide; `/tmp/.../be-imgfix` prunable |
| Auto-deploy | `aureon-deploy.timer` (1 min) → **installed** `/usr/local/libexec/aureon/deploy-poll.sh` via drop-in `zz-production-frontend.conf` (`FRONTEND_DIR=…-dev02`, `FRONTEND_BRANCH=dev02`); last frontend deploy f12afea 2026-12-22 06:27Z |
| CI | GitHub Actions `ci.yml` (unit), `nightly.yml` (db); no Jenkins. Merge to `main` deploys regardless of CI status |

## 2. Infrastructure issues — verification (production, read-only)
| Reported issue | Status 2026-12-22 | Evidence | Fix prepared |
|---|---|---|---|
| Frontend deploy follows dev01 | **Not true at runtime** — production deploys dev02 via the systemd drop-in; the **repo copy** of the poller was stale (dev01, `.git` dir check, no frontend env) | `diff` installed vs repo; deploy.log `frontend OK f12afea` | repo poller made byte-identical to installed (branch `fix/phase1-stabilization`) |
| Research worker missing from COMPOSE_PROFILES | **Confirmed** `.env:374 COMPOSE_PROFILES=coding,imaging,dhan,music` | `.env` | runbook §7 (owner edits `.env`) |
| Research container on outdated code | **Confirmed** `aureon-research` created 2026-11-23, dangling image `812179b43712`; api image = 01ee9ae | `docker ps`, `docker inspect` | runbook §7 recreate |
| Orchestrator worker not running | **Confirmed** — no compose service existed at all; worker also never touched its liveness file | `compose.yaml` service list | `orchestrator-worker` service, profile `orchestrator` (off), liveness touch |
| Coding agent NO_MODEL | **Confirmed** `app/workers/coding.py:148 ollama = None`; heartbeat showed `"model": ""`; `agents.code_tasks` has 0 rows | `agents.agents` row `coding` | heartbeat now states `code_tasks: disabled` + reason; **no credentials added** |
| Backtests stuck `running` after restart | **Confirmed in code** (`claim_backtest` set `running` with no lease, no sweep); **0 rows in prod** today | `services/research.py:764-781` (main) | migration 0040 + leases + sweep |
| Registry monitoring writes best-effort | **Confirmed** (swallowed) | `app/agents/registry.py` | failures logged, counted, surfaced in heartbeat |
| `AiAnalysis.model` = configured model | **Confirmed** `agents/research/ai.py:131` | — | records `res.message.model` |
| FE fabricated orchestration status / sample ids | **Confirmed** `OrchestrationDialog.vue:26-28,44-49` | — | FE `b861137`, `f09477b` |
| FE approval `executed` on any 2xx | **Confirmed** `services/approvals.ts:74-77` | — | FE `b861137` |
| FE execution history browser-local | **Confirmed** (Agents activity from `ws.log`; 1 s tick faked progress) | `integrations/store.ts:81` | FE `b861137` |
| FE OpenAPI outdated | **Confirmed** 284 paths vs backend 341 | — | regenerated |
| **New**: `mt5.bars` corrupt rows | 6,212 of 6,342 rows have `ts` ≈ 1970-01-01 00:00:01.77 (epoch-unit bug in ingest) | read-only SELECT | not fixed (data change; Phase 7 / owner) |
| **New**: dhan-feed `error` | `waiting_config` — Dhan login missing (real state, not a defect of this work) | `agents.agents` | none (owner config) |

## 3. Capability map
See 02 §1 (existing), §2 (shared plugins), §3 (future agents). Engine/AI/sandbox/research facts: 04, 05, 07, 10.

## 4. Consolidation audit (VERIFIED; corrects Phase 0 counts)
### 4.1 Agent concepts — 3
| | Heartbeat registry | Orchestrator manifests | Chat personas |
|---|---|---|---|
| Source | `app/agents/registry.py:31,60,198`; `app/models/agents.py:35-100` | `app/orchestrator/registry.py:65,136,367` | `app/ai/agents.py:13-92` |
| Consumers | every worker heartbeat; scheduler; FE `src/services/agents.ts` | `app/main.py:87`; `/api/v1/orchestrator/agents*`; **no FE consumer** | `ai/chat.py`, `assist.py`, `voice.py`, `agents/research/ai.py` |
| DB | `agents.agents/agent_runs/agent_logs` | none (code + `ORCH_EXTERNAL_AGENTS`) | `ai.usage` budgets |
| Difference | runtime liveness | capability/scopes/adapter | prompt + budget (not an executor) |
**Canonical**: manifest = capability record, heartbeat = runtime state (already joined via `internal_ids`, `registry.py:439-451`); personas renamed "chat personas". **Strategy**: catalogue view joining both; FE moves to `/api/v1/orchestrator/agents`; `/api/agents` kept one release. **Risk**: low.

### 4.2 Approval systems — 2, chained
`audit.approval_*` engine (`app/services/approvals.py:145,159,311-379,457`; kinds `trading.paper_intent`, `orch.step`, `github.*`; 160 expired + 1 executed rows) vs `ai.approvals` (`app/ai/approvals.py:72-160`, executor `paper_trade` only, **0 rows**). An approved AI `paper_trade` creates a paper intent that needs a *second* engine approval (`app/api/v1/paper.py:279,460`).
**Canonical**: engine. **Strategy**: register `ai.paper_trade` ExecutorSpec, `ai/approvals.file()` → `ApprovalGate.request`, keep daily limit as policy, `/api/ai/approvals` adapter, freeze then drop table (no backfill needed). **Risk**: TTL/daily-limit semantics; decide one vs two approvals.

### 4.3 Durable job systems — 9 (not 2)
| Table | Recovery today |
|---|---|
| `agents.scheduled_jobs` | lease + backoff (`workers/scheduler.py:785-872`) |
| `orch.tasks/steps/events` | lease + `recover_expired` + idempotency (`orchestrator/task_store.py`) |
| `music.render_jobs` | renewed lease, SIGTERM requeue (`workers/music.py`, `music/jobs.py:253`) |
| `agents.image_jobs` | startup requeues **all** running (unsafe with >1 worker) (`workers/imaging.py:128-158`) |
| `agents.code_tasks` | startup fails **all** running (`workers/coding.py:45-60`) |
| `agents.repair_tasks` | status only (`services/repairs.py:364-381`) |
| `trading.backtest_runs` | **none** → fixed on branch (0040) |
| stock signal runs | 1 h stuck timeout (`services/stock_signals.py:59,212-221`) |
| github webhook events | `next_attempt_at` retry (`services/github_webhooks.py:400-410`) |
**Canonical**: `orch.tasks`; scheduler becomes trigger only; domain tables become result stores with `orch_task_id`. **Strategy**: port lease/recover pattern to image/code tasks next (Phase 3), then route through orch actions. **Risk**: orch runner only knows Freefall today.

### 4.4 Registry-like maps — 11+
Scheduler `TASKS` (33, `workers/scheduler.py:557`), orch `ACTIONS` (3, `orchestrator/actions.py:55`), AI `Tool` registry (21, `ai/tools/registry.py:158`), `strategies.REGISTRY` (2), approval `ExecutorRegistry`, `ai.approvals EXECUTORS`, `CentralRegistry`, `repair_recovery.ACTIONS` (`services/repair_recovery.py:191`), `app_settings.REGISTRY` (`:106`), music providers (`music/providers.py:93`), AI `TURNS` (`ai/turns.py:94`), voice `PROVIDERS`, `dhan_connection.ACTIONS`.
**Canonical**: one typed plugin registry for *executable* capabilities (03 §2) with adapters; config maps stay. **Risk**: Tool JSON-schema subset vs pydantic models.

### 4.5 EMA/ATR — 3
| | EMA seed | ATR |
|---|---|---|
| frozen `app/aureon/indicators.py:12-15` (**never edit**) | y0 = x0 | Wilder seeded with TR0 |
| research `app/agents/research/indicators.py:58-115` | SMA of first n | Wilder seeded with SMA of TR[0:n] |
| `app/services/mt5_dataset.py:95-137` | y0 = x0 | SMA-seeded Wilder on bad-tick-cleaned H/L |
Frozen EMA ≡ mt5_dataset EMA; research ATR ≡ mt5_dataset ATR only without cleaning. **Canonical**: research module + `seed=` and `clean_badticks` options; frozen stays isolated with parity tests. **Risk**: stored signals change if a consumer switches seeding.

### 4.6 Price-bar stores — 4 (not 3)
`trading.market_candles` (842,225 rows, 245 instruments, 2016-12 → 2026-12-14), `mt5.bars` (6,342; 6,212 corrupt), `aureon.bars` (0), `mt5.candles` (0). **Canonical**: `trading.market_candles`. **Strategy**: views `aureon.v_bars`/`mt5.v_bars`, dual-write mt5 ingest, retire empty stores, frozen V1.6.3 reads via view with float casts. **Risks**: Numeric vs float8 in frozen detector; `TIMEFRAMES` lacks `M30`; MT5 symbols must exist in `trading.instruments`.

### 4.7 Other
~209 `/api/v1/*` vs ~146 `/api/*` routes; dead `ai.model_calls` (no writer, 0 rows; docstring points to nonexistent `services/model_router.py`); `app/agents/ollama|openrouter` contain only `__pycache__`.
**Deprecation order**: dead code → leases for image/code tasks → mt5.bars cleanup → fold `ai.approvals` → agent catalogue view → plugin registry (Phase 2) → bars views → indicator seed options.

## 5. Phase 1 stabilization changes (local validation)
### 5.1 Backend — branch `fix/phase1-stabilization`, commit 99fbbfa + review commit (see §5.3)
| Change | Source |
|---|---|
| Migration 0040: `backtest_runs.lease_owner, lease_expires_at, heartbeat_at, attempts` (+check, partial index) | `alembic/versions/20261222_0040_backtest_leases.py` |
| Leased claim (SKIP LOCKED), renewal, stale sweep (requeue ≤ `BACKTEST_MAX_ATTEMPTS`=2 else `failed lease_expired`), graceful release, lease-checked final write (no trades written on `lease_lost`) | `app/services/research.py:772,808,835,909,944` |
| Worker: unique id per start, sweep at start + every lease/3, claims one at a time, releases on SIGTERM; backtests execute in a thread (`asyncio.to_thread`) so renewal keeps running | `app/workers/research.py:161,304,324,574` |
| Registry write failures logged (`agent_registry_write_failed`), counted, re-raised, surfaced as `details.registry_write_failures` | `app/agents/registry.py:73,91,266` |
| `AiAnalysis.model` = response model | `app/agents/research/ai.py:132` |
| Repo poller = installed poller; dev01 references → dev02 | `scripts/ops/deploy-poll.sh`, `deploy/systemd/aureon-deploy.service`, `docs/deploy-automation.md` |
| `orchestrator-worker` service (profile `orchestrator`, off, hardened, no socket) + liveness touch | `compose.yaml:294`, `app/workers/orchestrator.py:134` |
| Coding heartbeat: `code_tasks: disabled`, reason NO_MODEL | `app/workers/coding.py:136` |
| Runbook (deploy, health checks, rollback per change) | `docs/ops/phase1-stabilization-runbook.md` |

### 5.2 Frontend — branch `fix/phase1-integrity`, commits b861137, f09477b
See 09 §2. Tests: vitest 236/236 (44 files), `vue-tsc -b` pass, `vite build` OK — Node 22 container, `--network none`.

### 5.3 Independent review findings (this audit)
| Finding | Severity | Resolution |
|---|---|---|
| `orchestrator-worker` would not reach Postgres in prod: DB is on `spasta-db`, joined only via the untracked `compose.override.yaml` | would break activation | runbook §5 now requires the override line + a `docker compose config` check |
| After deploying 0040, the **old** `aureon-research` container keeps running pre-0040 code (no lease, no sweep) until recreated | durability not effective until §7 | runbook §1 ordering caveat |
| FE `integrations/store.ts:50` default selection `'a1'` (sample id) | nit | removed, FE f09477b |
| No process-level crash test | test gap | added `tests/test_backtest_restart_e2e_db.py`: SIGKILL of a claiming process → sweep requeues → new worker completes once; stale holder's write rejected; 40 concurrent claims over 20 runs never share |
| `ai.usage.model` still records requested model | known, deferred | Phase 2 attribution (05) |
| `POST /api/code/tasks` still accepts tasks while no model | known | PROPOSED 409 up front (Phase 2/3) |

### 5.4 Test evidence (local validation, re-run independently by the reviewer)
| Check | Result |
|---|---|
| Backend unit `pytest -m "not db"` (branch) | **1834 passed, 72 skipped, 0 failed** (agent baseline on main: 1826/72/0) |
| Backend db `pytest -m db` (branch, throwaway Postgres 17 + Redis 7.4) | **555 passed, 7 skipped, 18 failed, 1 error** |
| Same 19 failing tests on unmodified `main` 01ee9ae | **18 failed, 1 error** → all pre-existing (TD-08), none introduced |
| Lease/recovery/idempotency db tests (`test_backtest_leases_db.py` 7, `test_backtest_restart_e2e_db.py` 2, `test_orchestrator_tasks_db.py` incl. lease-lost, expired-lease retry, outcome_unknown) | pass |
| Real crash: SIGKILL of claiming process → requeue → new worker completes once; stale write rejected | pass |
| Concurrency: 40 concurrent claims over 20 queued runs | each run claimed exactly once |
| Migration 0039→0040→0039→0040 (alembic, throwaway DB) + `test_migrations_rollback.py` | pass (9/9) |
| `main` backtest code on 0040 schema (image-rollback compatibility) + legacy `running` rows recovered by new sweep | pass |
| `ruff check`, `ruff format --check`, `mypy app` (branch) | pass |
| FE `vue-tsc -b`, vitest (Node 22, `--network none`) | pass; **236/236** (44 files) |
| FE↔BE contract: every FE `/api` literal vs regenerated OpenAPI (341 paths) | all match except TD-01 (2 writing endpoints) |
| Test containers (`phase1-testdb/redis`, `p1v-testdb/redis`) | removed |

### 5.5 Commits (local only, not pushed)
Backend `fix/phase1-stabilization`: 99fbbfa, b580a0e. Frontend `fix/phase1-integrity`: b861137, f09477b.
Docs `docs/dynamic-agents-phase1`: planning set (this directory).

## 6. Production validation (not performed — requires owner approval)
Deploy, migration 0040 on prod DB, `research`/`orchestrator` profiles, research container recreation, post-deploy smoke
(runbook health checks, integration matrix I10 in 12 §5).

## 7. Technical debt register
| Id | Item | Target phase |
|---|---|---|
| TD-01 | FE calls `/api/v1/writing/config`, `/api/v1/writing/suggest` (`src/services/writingAssistant.ts:72,91`); no backend route | 6 |
| TD-02 | `mt5.bars` 6,212 rows with 1970 timestamps; ingest epoch-unit bug | 7 (data fix needs owner approval) |
| TD-03 | `ai.usage.model` = requested model; Claude CLI calls unaccounted | 2 |
| TD-04 | Coding worker: no model; API accepts tasks; container joins `spasta-db`; full `.env` in every worker | 3 |
| TD-05 | `image_jobs`/`code_tasks` startup recovery unsafe with >1 worker | 3 |
| TD-06 | Orchestrator task endpoints untyped (`dict[str, Any]`) | 2 |
| TD-07 | Merge to `main` deploys even when CI is red; FE CI should pin Node 22 (Node 26 jsdom `localStorage` breaks 22 tests) | 2 (ops) |
| TD-08 | Pre-existing db-suite failures (music library FileNotFound ×15, screener inline, mt5 retention, backup/restore drill, music upload error) | 2 (triage) |
| TD-09 | Orchestrator worker not in agent registry (container healthcheck only) | 3 |
| TD-10 | `test_research_db.py:245` mypy attr-defined (`NotSupported` not exported) | 2 |
| TD-11 | Stray worktree `/tmp/tmp.L9KTSvp5Fb/aureon` (`fix/dev02-production-deploy`) | owner |
