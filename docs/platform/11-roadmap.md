# 11 — Eight-phase implementation roadmap

Common to every phase: work in a worktree branch; full backend suite (unit + `db` against a throwaway Postgres) and FE
`vue-tsc` + vitest green and totals read before merge; merge to `main` auto-deploys (backend) / `dev02` (frontend) via
`aureon-deploy.timer` — **merging is the deploy**, so owner approval precedes every merge; new tables added to
`db_clean`; migrations applied by the existing migrate service during deploy; rollback = `git revert` merge commit +
`alembic downgrade -1` (all migrations reversible) + profile removal where a service was added. Pause auto-deploy:
`touch /mnt/spasta-data/logs/DEPLOY_PAUSED`.

## Phase 1 — Audit completion, architecture mapping, infrastructure stabilization (this phase)
* **Scope**: audit (01–02), architecture (03–12), stabilization branches (backend `fix/phase1-stabilization`, FE `fix/phase1-integrity`).
* **Reuse**: everything in 02 §1.
* **Source changes**: backtest leases/recovery; registry write-failure visibility; `AiAnalysis.model` truth; repo poller = installed poller; orchestrator compose profile (off); coding NO_MODEL honesty; FE: no fabricated orchestration status, real approval outcome, backend-sourced activity, regenerated OpenAPI types.
* **Migrations**: 0040. **API**: none new. **Deps**: none.
* **Security**: no new secrets, no new running services.
* **Tests**: existing suites + new unit/db tests per fix (01 §5, 09 §2).
* **Acceptance**: docs reviewed; branches green; runbook exists; nothing deployed.
* **Deploy**: owner approves → backup → merge backend PR (deploys 0040; old research container still runs pre-0040 code) → add `research` to `COMPOSE_PROFILES`, `docker compose up -d --force-recreate research-worker` (durability effective only from here) → merge FE PR. Orchestrator worker stays off (Phase 3); activating it also needs `orchestrator-worker` added to the untracked `compose.override.yaml` (`spasta-db` network). **Rollback**: runbook `docs/ops/phase1-stabilization-runbook.md`.

## Phase 2 — Shared Python plugin registry, execution contracts, durable tracing
* **Scope**: `PluginSpec`, registry + DB mirror, adapters for ACTIONS/Tools/TASKS/strategies (wrap, no rewrite), trace context, spans, `ai.usage` attribution, Claude CLI usage rows, Observatory read API (runs, AI calls).
* **Reuse**: `ActionSpec`, `Outcome`, tool registry, gateway, `_event()` choke point.
* **Source changes**: new `app/plugins/{contract,registry,adapters}.py`, `app/observability/trace.py`; `app/ai/gateway.py` + `app/ai/providers/base.py` take `CallContext`; `app/orchestrator/task_store.py:_event` writes trace/span; `app/integrations/claude_cli.py` writes usage rows; `api/v1/plugins.py`, `api/v1/observatory.py`.
* **Migrations**: 0041–0043. **API**: `/api/v1/plugins*`, `/api/v1/observatory/*` (read).
* **Deps**: none. **Security**: plugin approval/revoke admin + re-auth; redaction of step I/O.
* **Tests**: contract round-trip for every adapted plugin; gateway call without context in workflow → error; usage rows carry trace ids; event chain verification.
* **Acceptance**: all existing registries discoverable via `/plugins`; 100 % workflow AI calls attributed; no behaviour change for chat/scheduler (golden tests).
* **Deploy/Rollback**: merge; migrations additive; feature flag `PLUGINS_REGISTRY_ENABLED`; rollback = flag off + revert.

## Phase 3 — Python runtime, sandbox, workflow engine extension
* **Scope**: workflows/versions, compiler, DAG/parallel/conditions/foreach, step leases + renewal, checkpoints, partial re-run, cron trigger via scheduler, PluginDispatcher, sandbox launcher + image + filtered proxy, secret broker; deploy orchestrator worker (profile `orchestrator`).
* **Reuse**: `orch.*` leases/recovery/idempotency/approvals, scheduler (cron trigger), hardened compose anchor, `app/music/fetch.py` SSRF rules, `services/app_settings.py` (secrets).
* **Source changes**: `app/orchestrator/{workflows,compiler,dispatcher,expr}.py`, `task_store.py` ready-set + step leases + renewal, `task_runner.py` dispatcher, `app/sandbox/{launcher,io}.py`, `docker/sandbox/Dockerfile`, compose services `sandbox-launcher` + restricted proxy, `compose.override.yaml` cleanup (coding worker off `spasta-db`).
* **Migrations**: 0044–0045. **API**: workflows, versions, runs. **Deps**: optional gVisor install (owner approval, host change).
* **Security**: 07 in full; remove `spasta-db` from coding worker override (R1).
* **Tests**: engine invariants (04 §7), chaos tests (kill worker mid-step, lease expiry, duplicate claim), sandbox escape tests (network, fs write, fork bomb, memory, timeout, env secrets absent, docker socket absent).
* **Acceptance**: det workflow survives worker restarts with exactly-once semantics for idempotent steps; sandbox checklist (07 §6) passes.
* **Deploy**: merge → add `orchestrator-worker` (and sandbox services) to the server-local `compose.override.yaml` with `spasta-db` → add `orchestrator` (and `sandbox`) profiles. **Rollback**: remove profiles, revert, downgrade.

## Phase 4 — Dynamic AI workflow builder & capability generation
* **Scope**: registry search, composition loop with compiler feedback, CapabilityRequest, generator → validation pipeline (07 §5) → approval.
* **Reuse**: registry search + compiler (Phases 2–3), gateway budgets, sandbox validation, Approval Center.
* **Source changes**: `app/builder/{compose,capability_request,generator,validate}.py`, `api/v1/builder.py`.
* **Migrations**: 0046. **API**: `/api/v1/builder/*`. **Deps**: ruff, bandit, pip-audit in sandbox build image.
* **Security**: AI never executes outside sandbox; builder budget caps; every call traced.
* **Tests**: builder reuses existing plugin when one matches (no codegen); generated plugin failing static/tests is never approvable; prompt-injection fixtures.
* **Acceptance**: ≥ X % of test intents satisfied by composition only; zero unapproved generated code executed.
* **Deploy**: merge with `BUILDER_ENABLED=false`; enable for admin only after acceptance. **Rollback**: flag `BUILDER_ENABLED=false`; revoke any generated plugin versions.

## Phase 5 — Observatory, AI accounting, human controls, dependency reduction
* **Scope**: summaries, signatures, shadow comparison, replacement proposals, caching, budgets per workflow, fold `ai.approvals` into audit engine.
* **Migrations**: 0047. **API**: observatory summaries, replacement candidates.
* **Tests**: signature aggregation, shadow runs never affect outputs, approval migration preserves TTL/daily-limit semantics.
* **Acceptance**: monthly report of AI cost, avoided cost, candidates; one approval system.
* **Reuse**: gateway prompt caching, `app/ai/budget.py`, `ApprovalGate`, `ExecutorRegistry`. **Source changes**: `app/ai/gateway.py` (cache/replay), `app/ai/approvals.py` → engine adapter, new `app/observatory/*`. **Deps**: none (Phase 2–3). **Security**: shadow plugins run in sandbox, read-only; replacement = new workflow version needing approval; AI kill switch per workflow (flag). **Deploy**: merge; flags `AI_SHADOW_ENABLED`, `AI_CACHE_ENABLED` default off, enable after review. **Rollback**: flags off; revert; `ai.approvals` kept read-only until a later drop migration, so revert is lossless.

## Phase 6 — Astra Agent Studio, chat & voice
* **Scope**: Studio views (09 §4): Agent Dashboard, Workflow Builder (visual), Plugin Library, Observatory, AI Control Center, Approval Center, Execution History, Data Hub, Scheduler, Token/Cost analytics; chat/voice → builder/run.
* **Deps**: graph editor (`@vue-flow/core`), chart lib, data grid; router or full-screen views.
* **Tests**: vitest per view, Playwright e2e (desktop + mobile viewport), a11y checks; "no fabricated status" tests.
* **Acceptance**: every status rendered traces to an API field; mobile layouts usable at 390 px.
* **Reuse**: 09 §1 (client, stores, GlassDialog, themes, inbox, artifacts, SSE). **Source changes**: FE `src/features/studio/*`, router; backend response models for orch endpoints (TD-06), `/api/v1/observatory` SSE. **Migrations**: none (uses 0041–0047). **API**: consumes 08 §2; adds chat/voice → `POST /api/v1/builder/compose`. **Security**: approvals keep password re-auth; no secrets in browser; generated-plugin code shown read-only, never executed client-side outside `SandboxFrame`. **Deploy**: merge to `dev02` (auto-deploy); Studio behind a UI flag first. **Rollback**: revert merge on `dev02` (poller redeploys previous build) or flag off.
* **Technical debt carried in (register in 01 §7)**: TD-01 writing assistant endpoints `/api/v1/writing/config` and `/api/v1/writing/suggest` are called by FE `src/services/writingAssistant.ts:72,91` but do not exist in the backend — implement (via gateway, traced) or remove the FE feature.

## Phase 7 — Aureon Backtesting Framework
* **Scope**: 10 in full (datasets, detectors, opportunity analysis, walk-forward, sealed holdout, replay, overlays, Sonnet review, Python validation).
* **Migrations**: 0048 (+ bars views). **Deps**: pyarrow (and scipy if needed); `lightweight-charts` FE.
* **Security**: AST no-order bans on all research code/plugins; holdout access audited.
* **Tests**: detector unit tests with hand-labelled fixtures; causality tests (feature at i unchanged when bars > i mutate); walk-forward split leakage tests; review output schema tests.
* **Acceptance**: improvements accepted only with OOS + holdout validation recorded.
* **Reuse**: `backtest.py`, strategy registry, indicators, `run_backtest` leases (Phase 1), research worker, artifacts, gateway. **Source changes**: `app/research/datasets.py`, `app/agents/research/detectors/*`, walk-forward module, `api/v1/research.py`; FE Research Workspace + Data Hub. **API**: `/api/v1/research/*` (08 §2). **Deploy**: merge; migration 0048 additive; detectors are det plugins (no AI); Sonnet review step `optional` until validated. **Rollback**: revert + `alembic downgrade` (datasets files kept on disk under `DATA_ROOT/datasets`); bars views dropped without touching base tables.

## Phase 8 — E-commerce & flight comparison, optimisation, hardening
* **Scope**: net/browser plugins in sandbox with egress allowlist, compare.rank, e-commerce then flights (ToS review per site); performance tuning; security review; load tests; backup/restore drill coverage for new tables.
* **Tests**: recorded-fixture scraping tests; egress denial tests; cost regression.
* **Acceptance**: comparison workflows deterministic after page fetch; AI optional.
* **Reuse**: `app/music/fetch.py` SSRF rules, sandbox (Phase 3), compare plugins, scheduler triggers, artifacts. **Source changes**: `app/plugins/net/*`, `app/plugins/compare/*`, sandbox image with Chromium. **Migrations**: plugin rows only (data), optional `research`-style result tables per domain (additive). **API**: none new beyond workflows/plugins. **Deps**: playwright + Chromium in sandbox image only, bs4/lxml. **Security**: egress allowlist per plugin; robots/ToS review recorded per site; no credentials for third-party sites without approval; rate limits. **Deploy**: merge; new sandbox image digest approved; plugins approved per version. **Rollback**: revoke plugin versions (07 §5); revert image tag.
