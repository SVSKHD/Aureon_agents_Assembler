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
| I8 | Backtest status after worker restart | `GET /api/trading/backtests/{id}` status from `trading.backtest_runs` (lease recovery, migration 0040) | backend db tests on branch `fix/phase1-stabilization` | see 01 §5 |
| I9 | AI analysis model shown | `trading.ai_analyses.model` = model actually returned | backend unit test on stabilization branch | see 01 §5 |
| I10 | Live smoke (post-deploy, owner-approved) | `curl /api/health/ready`, open Orchestration + Agents dialogs as admin and as user | manual checklist in runbook | not run (no deploy) |
