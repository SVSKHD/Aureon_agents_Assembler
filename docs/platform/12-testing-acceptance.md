# 12 — Testing & acceptance plan

## 1. Existing test assets (VERIFIED)
Backend: pytest, ~139 files, `db`-marked tests need Postgres (`tests/conftest.py`), fakes `tests/fake_claude.py`,
`fake_image_agent.py`; route-auth test `tests/test_route_auth.py`; no-order AST tests (`test_aureon_unit.py:332`,
`test_dhan_read_only.py`). CI: GitHub Actions `ci.yml`, `nightly.yml` (no Jenkins). **Merge to `main` deploys even when
CI is red** (risk; recommend required status checks).
Frontend: vitest (~40 files), `vue-tsc`; no e2e, a11y or lint gates.

## 2. Gates per change
1. Full backend unit suite + `db` suite on a throwaway Postgres 17 (never production DB); totals read and recorded.
2. Migration upgrade + downgrade round-trip for each new revision.
3. FE `vue-tsc` + vitest (+ Playwright from Phase 6).
4. Security review skill (`/security-review`) on sandbox, plugin, approval, auth changes; `/code-review` on every PR.

## 3. Cross-cutting invariant tests (added as phases land)
| Invariant | Phase |
|---|---|
| Deterministic workflow ⇒ zero gateway calls (gateway patched to raise) | 2–3 |
| Every workflow AI call has task/step/trace/purpose | 2 |
| Step runs at most once concurrently; restart mid-step recovers per retry rules | 3 |
| Plan hash stable for same definition | 3 |
| Revoked plugin cannot run | 2–3 |
| Sandbox: no network, no secrets, no docker socket, limits enforced | 3 |
| Generated plugin never executes before approval | 4 |
| UI never shows a status not present in API data | 1, 6 |
| Research code imports no order/broker APIs | 7 |
| Holdout metrics unavailable before freeze; each access logged | 7 |
| Backtest stuck-run recovery after worker kill | 1 |

## 4. Phase 1 acceptance criteria
* All 13 planning topics documented with VERIFIED/PROPOSED labels — 00–12.
* Infrastructure issues re-verified on 2026-12-22 (01 §2).
* Stabilization branches committed locally, tests run, totals recorded (01 §5).
* Runbook with health checks and rollback for every production step.
* No production deploy, push, migration, new worker or new credential.

## 5. Frontend ↔ backend integration test matrix (Phase 1)
Contract check (VERIFIED 2026-12-22): every `/api/...` literal in FE `src/**/*.{ts,vue}` (excluding tests/mocks) was matched
against the regenerated `src/api/openapi.json` (backend 01ee9ae, 341 paths). Unmatched: `/api/finance/documents` (label
string; real calls use `/{namespace}` paths — OK), `/api/v1/music/admin` (base prefix — OK), **`/api/v1/writing/config` and
`/api/v1/writing/suggest` (called by `src/services/writingAssistant.ts:72,91`; no backend route — pre-existing defect, outside
Phase 1 scope)**. Typed paths are additionally checked by `vue-tsc` against `schema.d.ts`.

| # | FE surface | Backend contract | Test (where) | Status |
|---|---|---|---|---|
| I1 | Orchestration graph nodes/edges | `GET /api/agents`, `GET /api/scheduler/jobs`, `GET /api/health/ready`, integrations `claude_api` | `src/features/v4/__tests__/orchGraph.test.ts` (unknown when absent, no sample ids) | pass |
| I2 | Approval outcome (engine) | `POST /api/v1/approvals/{id}/approve` → `ApprovalOut.status` executed/failed/pending; 409 `approval_invalidated` | `src/services/__tests__/approvalOutcome.test.ts` | pass |
| I3 | Approval outcome (Claude tool) | `POST /api/ai/approvals/{id}` → `status`, `error` (`app/ai/approvals.py` decide) | `approvalOutcome.test.ts` | pass |
| I4 | Agent activity | `GET /api/v1/audit/events?event_type=agent_|scheduled_job_` (prefix LIKE, `app/api/v1/audit_events.py:58`); event names from `app/api/v1/agents.py:199,255` | `src/services/__tests__/agentActivity.test.ts` | pass |
| I5 | No simulated agent progress in live mode | n/a (client) | `src/features/integrations/agentTick.test.ts` | pass |
| I6 | Branch delete unconfirmed keeps request open | approvals engine status | `branchBulk.test.ts` | pass |
| I7 | Typed contract | regenerated `openapi.json`/`schema.d.ts` | `npm run type-check` (vue-tsc -b) Node 22 | pass |
| I8 | Backtest status after worker restart | `GET /api/trading/backtests/{id}` status from `trading.backtest_runs` (lease recovery, migration 0040) | `tests/test_backtest_leases_db.py`, `tests/test_backtest_restart_e2e_db.py`; `BacktestRunOut` adds `attempts`, `lease_expires_at` (additive, FE unaffected) | pass (local) |
| I9 | AI analysis model shown | `trading.ai_analyses.model` = model actually returned | `tests/test_research_db.py::test_backtest_and_explanations_via_api` asserts response model recorded | pass (local) |
| I10 | Live smoke (post-deploy, owner-approved) | `curl /api/health/ready`, open Orchestration + Agents dialogs as admin and as user | manual checklist in runbook | not run (no deploy) |

## 6. Phase 1 final acceptance matrix (2026-12-22)
L = locally validated (worktrees, throwaway containers). P = production validation, **not performed** (needs owner approval).

| # | Requirement | Status | Source reference | Test evidence | Remaining defects | Blockers |
|---|---|---|---|---|---|---|
| 1 | Phase 0 report read and re-verified | Done | 01 §1–2 | read-only prod queries, `docker inspect`, `diff` | — | — |
| 2 | Repos/branches: backend `main`, FE `dev02`, separate worktrees, existing changes preserved | Done | 01 §1 | `git worktree list`; prod trees unchanged (`git status`) | stray `/tmp` worktree (TD-11) | — |
| 3a | FE deploy follows dev02 | Done (L); P already true | installed poller + drop-in; repo poller synced (99fbbfa) | `diff` = identical; `test_deploy_poll_follows_dev02_and_is_worktree_safe` | — | — |
| 3b | Research worker in profiles / fresh code | Prepared | runbook §7 | compose def verified | old container runs stale image | owner `.env` edit + recreate |
| 3c | Orchestrator worker | Prepared (off) | `compose.yaml:294`, `app/workers/orchestrator.py:134` | `test_compose_hardening.py`, liveness unit test | needs override entry (runbook §5) | owner; activation planned Phase 3 |
| 3d | Coding agent NO_MODEL | Honest state (L) | `app/workers/coding.py:136` | `test_coding_worker_heartbeat_says_it_has_no_model` | API still accepts tasks (TD-04) | model credentials need owner approval |
| 4 | Backtests survive restarts (leases, stale recovery, retries, safe restart) | Done (L) | migration 0040; `services/research.py:772-944`; `workers/research.py` | leases db 7/7, crash e2e 2/2, migration round trip, main-on-0040 compat | effective in prod only after research recreate | owner deploy |
| 5 | Registry writes observable | Done (L) | `app/agents/registry.py:73,91,266` | 2 unit tests | — | — |
| 6 | Durable execution design (checkpoints, step leases, restart) | Designed | 04 §3–4 | n/a (Phase 3) | — | — |
| 7 | FE: no hardcoded agent ids | Done (L) | `orchGraph.ts:54`; `integrations/store.ts:50` | `orchGraph.test.ts`; grep shows none outside mocks/tests | — | — |
| 8 | FE: no fabricated health | Done (L) | `orchGraph.ts` (`unknown` when unreported); fake tick removed | `orchGraph.test.ts`, `agentTick.test.ts` | approval engine/vault have no backend health → shown unknown | — |
| 9 | FE: accurate approval outcomes | Done (L) | `services/approvals.ts:60,68` | `approvalOutcome.test.ts`, `branchBulk.test.ts` | — | — |
| 10 | FE: authoritative execution history | Done (L) for agent activity | `services/agents.ts:126,156` → `/api/v1/audit/events` | `agentActivity.test.ts` | unified execution feed missing in backend (Phase 2); Timeline tab = user journal | — |
| 11 | OpenAPI regenerated | Done (L) | `src/api/openapi.json` (341 paths) | `vue-tsc -b` | regenerate again after backend merge (+2 additive fields) | — |
| 12 | Missing research / AI-usage integrations identified | Done | 09 §3 | contract scan | TD-01 writing endpoints | — |
| 13 | FE backward compatibility / no regressions | Done (L) | — | vitest 236/236 (was 224/224), build OK | Node 26 env issue (TD-07) | — |
| 14 | BE no regressions | Done (L) | — | unit 1834/72/0; db 555 pass, 19 pre-existing failures identical on main | TD-08 | — |
| 15 | FE↔BE API compatibility | Done (L) | 12 §5 | literal scan + type check + I1–I9 | TD-01 | — |
| 16 | Consolidation audit (sources, consumers, API, DB, differences, canonical, strategy, risks) | Done | 01 §4 | read-only code + DB counts | nothing consolidated (by design) | — |
| 17 | Shared framework architecture (registry, contracts, discovery, declarative workflows, builder, compiler, runtime, parallel/conditional, checkpoints, retry, approvals, validation, isolation, observatory, AI reduction) | Done | 03, 04, 05, 06, 07 | n/a | — | — |
| 18 | Observatory mapping; tracing before AI generation | Done | 05; roadmap Phase 2 before 4 | n/a | — | — |
| 19 | Sandbox architecture + comparison | Done | 07 | host facts verified (runc only, no gVisor, KVM present) | — | gVisor install = owner host change (Phase 3) |
| 20 | Backtesting framework mapping (research only) | Done | 10 | n/a | `mt5.bars` corruption (TD-02); research AST ban missing | Sonnet model id = owner decision |
| 21 | Future agents capability mapping | Done | 02 §3 | n/a | — | — |
| 22 | Astra integration, reusable components, responsive design, skills | Done | 09 | component inventory verified | no chart/graph libs yet | — |
| 23 | Eight-phase roadmap with all fields | Done | 11 | field check script: all 8 phases × 11 fields | — | — |
| 24 | 13 planning documents, no duplication, VERIFIED/PROPOSED labels | Done | `docs/platform/00–12` | link + consistency check | — | — |
| 25 | Runbook with health checks & rollback | Done | `docs/ops/phase1-stabilization-runbook.md` | commands checked against repo scripts | — | — |
| 26 | No deploy / push / prod migration / new worker / credentials | Met | — | prod containers & migration head unchanged (0039) | — | — |
| P | Production validation of all of the above | Not started | runbook | — | — | **owner approval to merge/deploy** |

## Phase 2 status (local validation, 2026-12-22)

Phase 2 acceptance is tracked in [PHASE_2_ACCEPTANCE_MATRIX.md](PHASE_2_ACCEPTANCE_MATRIX.md) and
the evidence in [PHASE_2_TEST_REPORT.md](PHASE_2_TEST_REPORT.md). The reference runner is now
`scripts/ops/test-baseline.sh` (TD-08, `docs/ops/test-baseline.md`). The Phase 1 baseline is unit
1909/0 failed and DB 583/0 failed; Phase 2 is unit 2297/0 failed and DB 667/0 failed. The 19 DB
failures listed in §6 of this document were environment- and date-dependent tests and are
resolved on the baseline branch.
