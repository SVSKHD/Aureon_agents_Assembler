# Phase 3: acceptance matrix

**Evidence labels:**
- **VERIFIED:** an automated test on this host proves it, with real Postgres 17, real worker processes or containers where stated.
- **VERIFIED (doc):** confirmed by reviewing code and config.
- **PARTIAL:** met, but with a documented limitation.

The exact counts are in `PHASE_3_TEST_REPORT.md`.

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | Phase 1 and Phase 2 functionality stays operational | VERIFIED | The full backend suite passes on the integration head. Phase 1/2 guard tests were updated only where they asserted pre-Phase-3 facts; all of them pass on baseline 9d1edb2. Sequential tasks run the unchanged `legacy_pass` (`test_orchestrator_tasks_*`, `test_plugins_orch_db`). The Phase 2 demos still pass (`test_plugins_demos_db`). |
| 2 | Registered trusted Python plugins execute successfully | VERIFIED | All 45 built-ins sync as active with closure checksums recorded (fresh PG17). Demos A, B and C run them through the graph engine (`test_graph_demos_db`). A reviewed imported plugin runs in the hardened sandbox (`test_sandbox_executor_db`). |
| 3 | Untrusted plugins require verified isolation | VERIFIED | Untrusted needs `runsc`; on this host it is refused as `isolation_insufficient` and the runner is never called. If the sandbox is disabled or unreachable, the result is `isolation_unavailable` and the plugin never runs in-process. Tests: `test_untrusted_needs_runsc_which_this_host_lacks`, `test_sandbox_disabled_or_unreachable_refuses_never_inproc`. |
| 4 | Hard resource limits are enforced | VERIFIED | Real containers: the memory bomb (96 MB limit, killed at a 96.8 MB peak), the forked memory bomb, CPU (2 s, still killed with SIGXCPU ignored), fork bomb and setsid escape (pids), oversized output, and a full tmpfs (`test_sandbox_docker.py`, 19 tests). |
| 5 | Timed-out workloads are terminated | VERIFIED | A wall timeout of 3 s kills at 3.34 s, including the whole process tree; the container is removed and orphans are reaped. For graph steps, a timeout becomes a retry, or `uncertain` if the step is not idempotent. |
| 6 | Parallel workflow execution works | VERIFIED | Three 1 s steps overlapped within 1.04 s; `max_parallel` is enforced (Demo A: 3 claimed in one transaction, then the 4th) (`test_graph_engine_db`). |
| 7 | Conditional branching works deterministically | VERIFIED | JSON-AST conditions with no eval (52 condition tests); Demo B branches; `condition_false` and `condition_error` skips; trigger rules. |
| 8 | Invalid workflow graphs are rejected | VERIFIED | The compiler rejects cycles, unknown and forward refs, unbounded or oversized foreach, incompatible schemas, inexact pins, schemas that are too complex (SR-02) and foreach keys that are too long (SR-04). All of this happens before execution, at publish and at run start (`test_workflow_compiler`, `test_wire_unit`, `test_security_review_unit`). |
| 9 | Interrupted workflows recover from checkpoints | VERIFIED | Real SIGKILL (20.3 s), SIGSTOP takeover (19.2 s, late result discarded), SIGTERM lease release (6.1 s) and `docker kill` of a worker container (20.1 s) (`test_recovery_demo_d`). Checkpoints are fenced (`test_graph_fencing_db`). |
| 10 | Duplicate side effects are prevented or safely reconciled | VERIFIED | `orch.side_effects` ledger (proceed, reuse or blocked; fenced commit); `uncertain` → admin reconcile; retry never re-queues an `uncertain` step (SR-05); long keys are hashed, not truncated (SR-11). Demos: exactly one committed ledger row per artifact (`test_graph_ledger_db`, `test_graph_demos_db`). |
| 11 | Plugin approval and version integrity are enforced | VERIFIED | The lifecycle includes `pending_approval`; activation needs an executed `plugin.version` approval (`test_lifecycle_api_db`). Versions are immutable (DB triggers). Integrity is checked through the closure checksum for built-ins, the artifact sha256 for sandbox versions, `pinned_checksums` at compile and at run start (409 `integrity_mismatch`), and the image pin (SR-13). Revocation is enforced at dispatch, at heartbeat and on dependents (SR-03). The 8 drafts were not activated. |
| 12 | Unauthorized access is blocked | VERIFIED | Admin routes are pinned (`test_route_auth`). Runtime API owner scoping (404), CSRF, `Idempotency-Key`, admin-only reconcile (403) (`test_runtime_api_db`). The stop side effect is task-scoped (`authorize_stop_target`, `test_wire_db`). Secrets are granted per version. |
| 13 | Cancellation and retry behaviour is verified | VERIFIED | A sandbox cancel kills the container (~1.5 s). Cancelling a graph run cancels its pending and running steps. `retry_run` re-queues only failed steps and their dependents, and independent successful steps are not re-run (`test_graph_engine_db`, `test_runtime_api_db`). |
| 14 | Durable traces accurately reflect execution | VERIFIED | Every engine event in section 7. The derived sandbox events. Execution resource columns are NULL when not measured (never 0). Run detail values equal the durable rows (`test_graph_run_detail_matches_durable_rows`, `test_runtime_api_trace_unit`). |
| 15 | Python-only workflows make zero model calls | VERIFIED | Runtime enforcement at every model entry point: gateway, providers, Anthropic SDK, Claude CLI and whisper. The demos run under `forbid_model_calls()` with zero `ai.usage` rows and `budget_used.ai_calls = 0`. The scope also follows raw threads and thread pools (SR-08, fixed in 58da1b1). |
| 16 | Existing AI budgets remain unchanged | VERIFIED (doc) | The diff against 9d1edb2 under `app/ai` is additive python-only guards only. No budget value or enforcement path changed, and attribution is unchanged. |
| 17 | Astra runtime controls use real backend data | VERIFIED | Types are generated from the integrated OpenAPI (identical to the final backend export). No fixtures or placeholders in the runtime workspace. Controls send `Idempotency-Key` and CSRF and map the real error codes (436 vitest tests, `vue-tsc` clean, build OK). **Not yet checked in a browser against a deployed backend.** |
| 18 | Database migrations pass upgrade and rollback testing | VERIFIED | On a fresh PG17: 0044 → 0049 → 0044 → 0049 (`alembic upgrade`/`downgrade`). The legacy CHECK names are restored on downgrade. `test_migrations_rollback` passes. **Not yet rehearsed on a restored production dump** (runbook §1.4). |
| 19 | Full backend and frontend regression suites pass | VERIFIED | Backend unit: 2607 passed, 0 failed. Backend DB (PG17): 755 passed, 0 failed. Sandbox Docker: 123 passed. Frontend: 436/436, `vue-tsc` clean, build OK. The only xfails are the documented open findings (strict). |
| 20 | Independent security review findings resolved or documented | VERIFIED | 13 findings: 12 fixed (SR-06c and SR-08 closed in 58da1b1, no xfail left). SR-09 is narrowed (Docker API allowlist) and the launcher stays off; its residual risk is documented (`PHASE_3_SECURITY_REPORT.md`, `PHASE_3_GVISOR_RUNBOOK.md`). |

## Brief constraints

| Constraint | Status |
|---|---|
| Extend the existing orch engine; no competing engine | Done: the same `orch.tasks`/`task_steps` tables, an `engine` column, and the legacy path kept as it was |
| Reuse the Phase 2 registry and contracts | Done: `PluginSpec`, `ExecutionRequest` and the `plugins.*` tables are extended, not replaced |
| No AI in scheduling, dispatch, retries, dependency resolution or execution | Done: deterministic compiler, conditions and claims |
| Preserve Freefall compatibility | Done: the legacy Freefall actions are unchanged; the stop class is task-scoped; `orch.freefall.task.cancel@1.1.0` stays a draft |
| Frozen trading strategies untouched | Done: `app/aureon/*` is not in the diff |
| No Dynamic AI Agent Builder | Done: not implemented |
| No deploy, push or production migrations | Done: nothing pushed; production is still at 9d1edb2 / 16287a8 / 0044 |
| gVisor: install needs sudo, so document and ask | Documented, not installed; untrusted plugins are refused |
| No silent downgrade to in-process | Done (test above) |
| No host packages; no root-owned script changes; production images and volumes kept | Done |
