# Phase 3 integration: policy/lifecycle hooks in the graph engine (branch `p3/wire`)

Based on 7caffee. Security review 87365e1 (p3/review) is cherry-picked. Nothing is pushed,
merged or deployed. The legacy sequential engine is unchanged, and so is
`orch.freefall.task.cancel@1.1.0`, which is still a draft. Everything here is deterministic
and makes no model calls.

## What is wired

| Item | Where | Behaviour |
|---|---|---|
| Compile stage | `app/plugins/workflows.py` `verify_pins`, `compile_policy`, `compile_v2`, `_start_graph_run` | Version creation and run creation both re-verify every exact pin with `closure.pinned_checksums`. They refuse with 409 `integrity_mismatch` when a pin does not verify now, or when it differs from the plan's `closure_checksum` / `artifact_sha256`. They then call `resolve_policy(stage="compile")`. At version creation the owner (`permission_denied`) and the launcher isolation are deferred. At run creation the owner's permission is final: 403 `scope_not_allowed`. Any other code is 422 `plugin_not_eligible`. The plan pins `artifact_sha256` only for bundles, so built-in plans keep their shape and sha |
| Stop scope | `app/orchestrator/policy_hooks.py` `dispatch_gate`, called by `task_runner._run_graph_step` before the executor | For a `side_effect=stop` version, the `task_id` target (a literal or an `exec:` ref) goes through `registry.stop_scope`, then `authorize_stop_target(owner, target, run_id)`, then `resolve_policy(stop_target_in_scope=…, worker_available=True)`. A refusal fails the step with `stop_target_out_of_scope` (final, never retried), records a `dispatch_refused` event and creates no execution. `worker_available=True` is passed only here, on the worker's dispatch path |
| Revocation at dispatch | same gate | A revoked version fails its step with `plugin_revoked` and is never dispatched |
| Revocation at heartbeat | `app/workers/orchestrator.py` `run_graph_claim`, `policy_hooks.heartbeat_action` / `flag_revoked` | Checked at each lease renewal, and once more after the step returns. `cancel_at_heartbeat` (category security, sandbox isolation) sets `Hooks.cancelled`, and the step fails with `plugin_revoked`. `finish_flagged` lets the step finish, then appends `plugin_revoked` (once) to `plugins.executions.policy_violations` |
| Dependents | `graph_store.revoked_before_finish`, `_advance` | A step whose plugin was revoked at or before it finished makes its dependents `skipped / upstream_revoked`, whatever their trigger rule. This propagates transitively. A step that finished before the revocation keeps its dependents |
| Shutdown grace | `app/core/config.py` `ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS` (float, default 20, 0..600) | `_shutdown_grace(settings)`. The environment variable still works through Settings. An invalid value now fails at startup instead of silently falling back to 20 |
| db_clean | `tests/conftest.py` `DB_CLEAN_TRUNCATE` | Now also truncates `plugins.lifecycle_requests` and `orch.control_requests` |
| 0049 indexes | `app/models/plugins.py` `ix_plugin_executions_finished`, `app/models/orch.py` `ix_orch_tasks_finished` | `alembic check` reports only the pre-existing `trading.instruments` drift. At 7caffee it also reported these two indexes |

### Freefall submit `task_id`

This needed no new recording:

- In the legacy engine, a `freefall.task.submit` step already stores `{"task_id", "status"}`
  as its step output, which `authorize_stop_target` reads.
- Graph runs cannot contain the Freefall wrappers. They are `worker` mode, which the
  compiler and `resolve_policy(stage="compile")` without a worker refuse. Submit is also
  approval-gated, and graphs refuse approvals.

Inside a graph run, a stop is therefore in scope only through a committed ledger record of
the run's own submit.

## Security review findings fixed here

- **SR-02.** `compiler._branches` is now deduplicated, with a cap of 10 000 nodes and a
  depth cap of 32. An `anyOf`/`oneOf`/`allOf` self-reference is refused as
  `schema_too_complex`, and `compile_workflow` never raises `RecursionError`.
- **SR-03.** Fixed by the revocation wiring above.
- **SR-04.** A foreach key is limited to `64 - len("[9999]")` = 58 characters at compile
  (`step_key_too_long`). Child keys are never truncated, and an older version with a long
  key fails the foreach with `foreach_key_too_long`. `claim_ready_steps` advances each run
  in its own savepoint. A run that raises is rolled back alone, backed off 60 s, and
  recorded as `advance_failed` (exception class only).
- **SR-05.** `retry_run` never re-queues `uncertain` steps. They stay uncertain until an
  admin calls `reconcile_step`.
- **SR-11.** A ledger key longer than 200 characters keeps a prefix and ends with
  `:h:<sha256 of the full key>`. Keys that fit are unchanged.
- **SR-12.** This also passes now, because the lock was regenerated (see below).

## Needs the lead

1. **`app/plugins/executor.py` must check the stop scope itself.** The lead owns this file.
   Today it calls `check_eligible` / `resolve_policy` without `stop_target_in_scope`, so it
   refuses every in-process `stop` even after the gate authorized the target. The fix is to
   call `registry.stop_scope(db, row, inputs=request.inputs, input_refs=request.input_refs,
   correlation_id=request.correlation_id, owner_user_id=permission.user_id,
   run_id=request.run_id)` and pass `scope.allowed` as `stop_target_in_scope` to
   `check_eligible`, which now takes that keyword, and to both `resolve_policy` calls. The
   test `tests/test_wire_db.py::test_stop_step_in_scope_succeeds_end_to_end` is
   `xfail(strict)` until then.
2. **`catalogue.lock.json` was regenerated** (`python -m app.plugins.closure --write`).
   (`app/core/config.py` is in the closure of one built-in only, `document.spreadsheet.text@1.0.0`, through `app.services.chat_attachments`; lead correction) and the lock was already stale at
   7caffee: `--check` failed there and the graph demos were refused. This will conflict with
   the lock you regenerated on feat/phase3-runtime. Regenerate it again after the merge.
3. **No migration.** The chain is unchanged.

## Tests

The new tests are `tests/test_wire_unit.py` (pure) and `tests/test_wire_db.py` (`db`). The
security-review tests for SR-02/03/04/05/11/12 are no longer xfail. SR-04 is split into three
tests: the compile bound, an old version that cannot stall other runs, and the per-run
savepoint.

All runs used `nice -n 15` against throwaway `postgres:17` (port 55526) and `redis:7-alpine`
(port 56526). No xdist was used.

**One pass over the full set** (`tests/test_graph_*`, `test_workflow_*`, `test_policy_*`,
`test_plugins_*`, `test_orchestrator_*`, `test_wire_*`, `test_security_review_{unit,db}`,
`test_lifecycle_api_db`, `test_runtime_api_db`, `test_sandbox_executor_db`,
`test_recovery_demo_d`):

- **Result:** 937 passed, 10 failed, 4 skipped, 4 xfailed.
- **Skipped:** the 4 sandbox cases skip because `SANDBOX_TEST_DOCKER` is not set.
- **Expected xfails:** SR-01, SR-07, SR-08 and the executor stop item above.
- **9 of the failures are `test_runtime_api_db`.** The lifespan startup timed out: the
  catalogue sync at startup takes longer than `asgi_lifespan`'s 5 s. The same 9 fail the same
  way at 7caffee. With `PLUGINS_SYNC_ON_STARTUP=false`, all 10 tests in that file pass on this
  branch.
- **The 10th failure is `test_plugins_api_db::test_signed_out_requests_are_refused`.** It is
  the same lifespan timeout under host load. That file passed 4/4 twice when rerun.

**Lint:** ruff check and ruff format --check are clean on app, tests and alembic.
`python -m app.plugins.closure --check` passes.
