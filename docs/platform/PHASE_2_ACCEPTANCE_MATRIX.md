# Phase 2 acceptance matrix

Status key: **Met (local)** = implemented and verified by tests on throwaway infrastructure.
Production validation is pending for every row, because nothing is deployed.

| # | Criterion | Status | Source | Test evidence | Remaining defects |
|---|---|---|---|---|---|
| 1 | A unified versioned plugin contract exists | Met (local) | app/plugins/contract.py (`PluginSpec`, `contract_problems`, `source_checksum`); [PLUGIN_CONTRACT.md](PLUGIN_CONTRACT.md) | library_unit (`test_contract_valid` per plugin), runtime_unit | P2-D1 (checksum scope) |
| 2 | Existing compatible capabilities are registered or wrapped | Met (local) | app/plugins/adapters/{research,documents,orch_actions}.py | library_unit (wrapped outputs equal direct calls), catalogue_db (49 specs synced) | Freefall wrappers are draft and worker-mode, not executable in Phase 2 (by design) |
| 3 | Deterministic capability discovery works | Met (local) | app/plugins/discovery.py; GET `/api/v1/plugins/discover` | runtime_unit (rules, ordering), review_api_db (caller-scoped reuse) | P2-D7 |
| 4 | Common Python capabilities are reusable across workflows | Met (local) | app/plugins/demos.py | demos_db `test_all_demos_share_plugins_with_zero_ai`: 9 plugins used by ≥2 workflows | — |
| 5 | Plugin versions are immutable | Met (local) | trigger `plugins.forbid_version_mutation` (0041); registry `VersionConflict`; executor checksum check | registry_db, review_db | P2-D1 |
| 6 | Inputs and outputs are validated | Met (local) | executor.py `execute` (pydantic models, size limits, NUL check) | executor_db, review_db | — |
| 7 | Execution traces are durable | Met (local) | 0042 trace columns; `plugins.executions`; events in the same transactions as state | orch_db (fresh-engine re-read, worker death), demos_db (trace through the API) | — |
| 8 | AI calls are attributed to execution steps | Met (local) | 0043; app/ai/budget.py `attribution()`; app/plugins/context.py | ai_attribution_unit/db | real provider calls not exercised (fake transports) |
| 9 | Token and cost accounting is verifiable | Met (local) | `ai_usage_for`, metrics `summary`; unknown counted separately | ai_attribution_db, review_api_db | P2-D14 (error settlement at $0, flagged unknown) |
| 10 | Three demonstration workflows execute with zero LLM calls | Met (local) | demos A, B (+Excel), C; [ZERO_TOKEN_EXECUTION_REPORT.md](ZERO_TOKEN_EXECUTION_REPORT.md) | demos_db under `forbid_model_calls`: 33 executions, 0 `ai.usage` rows, 0 guard attempts | — |
| 11 | Plugin reuse metrics are based on actual executions | Met (local) | app/plugins/metrics.py (SQL over durable rows) | demos_db (`distinct_runs` 1 → 2 after a re-run), review_api_db | — |
| 12 | Security and authorization tests pass | Met (local) | see [PHASE_2_TEST_REPORT.md §4](PHASE_2_TEST_REPORT.md) | full DB suite 667/0 failed; independent review findings 1–11 fixed with regression tests | P2-D2, P2-D3, P2-D13 |
| 13 | Database migrations pass | Met (local) | 0041–0043 | up, down to 0040 and up again; `alembic check`; Phase 1 code on the 0043 schema 96/96 | not applied in production |
| 14 | Existing functionality has no new regressions | Met (local) | — | unit 2297/0 failed (baseline 1909/0); DB 667/0 (baseline 583/0) | — |
| 15 | Frontend API contracts are synchronized | Met (local) | astra `feat/phase2-contracts` 411f292 | vitest 275/275, `vue-tsc` clean, OpenAPI 360 paths, no hardcoded ids | no UI by design; P2-D12 |
| 16 | Phase 3 can consume the registry and contracts without redesign | Met (assessment) | [PHASE_3_HANDOVER.md](PHASE_3_HANDOVER.md) | contract already requires sandbox for imported/AI-generated code; execution is adapter-independent; workflow versions are extensible | assessment, not a test |

## Not met or outside Phase 2 (explicit)

- **Production validation:** not done. Deployment requires owner approval, after Phase 1.
- **TD-07:** the gate is prepared but not installed, and GitHub branch protection is unverified.
  Both need the owner.
- **TD-01:** writing-assistant endpoints are still missing (Phase 6).
