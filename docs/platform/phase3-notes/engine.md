# Phase 3 workstream B+C: DAG workflow engine, reliability and recovery

Branch `p3/engine` (worktree `/home/svskhd8/work/p3-engine`), based on `feat/phase3-runtime`
76b94db, plus the lead's fix 9a4ef48 cherry-picked ("drop the sandbox_artifact CHECK"). No
push, no deploy, no production access.

Measurements come from the throwaway test stack:

- PostgreSQL 17 container, `--cpus 1 --memory 768m`;
- Redis 7;
- 4-core host;
- tests under `nice -n 15`.

Anything that was not measured is not given a number.

## What was built

The existing orch engine was extended, not replaced. `orch.tasks.engine` chooses the path:

- `sequential` tasks (Phase 1/2 workflows, v1 definitions) run exactly the code they ran
  before. `task_store.claim_due` and `recover_expired` now filter on
  `engine == 'sequential'`, and the old worker pass is kept, unchanged, as `legacy_pass`.
- `graph` tasks are v2 workflow runs.

| Piece | File | Notes |
|---|---|---|
| v2 definition models | `app/workflows/definition.py` | PHASE_3_CONTRACTS.md section 6. v1 stays in `app/plugins/workflows.py` |
| Conditions | `app/workflows/conditions.py` | Declarative AST (section 6.1): depth ≤ 8, ≤ 64 nodes, strings ≤ 256. A total, side-effect-free evaluator. No eval, exec, compile or regex. A bad condition gives `condition_error` and never raises |
| Compiler | `app/workflows/compiler.py` | A pure function; see "What the compiler checks" below |
| Versions and runs | `app/plugins/workflows.py` | `create_version` accepts v1 or v2. For v2 it stores `schema_version=2`, `plan` and `plan_sha256`. `start_run` for v2 re-checks the plan and the plugin checksums (409 `integrity_mismatch`) and owner eligibility, then calls `graph_store.create_graph_task`, which creates every static step up front |
| Graph store | `app/orchestrator/graph_store.py` | Claiming, leases, retries, foreach, recovery, controls and budgets; see "Graph store" below |
| Side-effect ledger | `app/orchestrator/side_effects.py` | `begin` answers proceed, reuse or blocked. Also `commit` (fenced), `abort`, `mark_uncertain`, `reconcile`, `lookup`, `for_step`, `for_task` |
| Step services (new) | `app/orchestrator/graph_runtime.py` | `PluginContext.checkpoint`, `last_checkpoint`, `side_effect_once` and `record_side_effect(kind, key=...)`. All fenced. They run on the worker loop, called from the handler thread |
| Runner | `app/orchestrator/task_runner.py` | `run_graph_step`; see "Runner and worker" below |
| Worker | `app/workers/orchestrator.py` | `run_once`, `GraphPool` and shutdown; see "Runner and worker" below |
| Demos | `app/plugins/demos.py` | `demo.products_parallel`, `demo.flights_conditional`, `demo.trading_research`. Built-in plugins only, python_only, `max_ai_calls: 0` |

### What the compiler checks

The compiler rejects:

- cycles, and reports the offending path;
- unknown refs, forward refs and self dependencies;
- duplicate step keys;
- unbounded or oversized foreach;
- too many steps, counting foreach expansions;
- conditions over the limits;
- schema incompatibility, checked against the pinned versions' stored JSON schemas;
- `python_only` together with a plugin that uses AI;
- plugin refs that are not exact pins;
- `approval_required` plugins, because graphs do not support approvals yet.

The plan it produces holds levels, edges, the policy for each step and checksums.
`plan_sha256` is deterministic.

### Graph store

**Claiming.** `claim_ready_steps` locks the run with `FOR UPDATE SKIP LOCKED`, so several
workers can work on one run safely. When it claims, it:

- applies the trigger rules `all_success`, `none_failed` and `all_done`;
- skips a step whose `when` is false (`condition_false` / `condition_error`);
- propagates `upstream_failed` and `upstream_skipped`;
- enforces `max_parallel`: the definition's value, capped by `ORCH_GRAPH_MAX_PARALLEL`;
- enforces the per-user running cap, which is shared with sequential tasks;
- respects pause, cancel and budgets.

**Leases and fencing.** Every step lease carries a fence, and each claim increments it.
The execution idempotency key is `graph-<step_id>-f<fence>`.

- `renew_lease` is the heartbeat. If the lease is lost, the attempt is cancelled.
- `finish_graph_step` is fenced. A finish from an old fence only records
  `late_result_discarded`.
- `save_checkpoint` is fenced, and a checkpoint can be at most 64 KiB.

**Retries.** The Phase 2 rules are reused (`tasks.should_retry`, `classify_error`).
Backoff is exponential, capped by `max_backoff_seconds` and
`ORCH_RETRY_MAX_BACKOFF_SECONDS`. If a non-idempotent step times out or its outcome is
unknown, the step becomes `uncertain`. An uncertain step blocks its dependents until an
operator calls `reconcile_step`.

**Foreach and failure policy.**

- Foreach expands, within its bound, into children `key[i]` (with `parent_step_id` and
  `iteration_index`), then fans back in. A ref to the parent resolves to the list of the
  children's outputs.
- `on_failure: fail_run` cancels the steps still pending. `on_failure: continue` lets the
  run succeed and records the tolerated failures.

**Recovery.** `recover_expired_steps` applies the Phase 2 execution-row rule to each fenced
attempt:

- If the execution finished, its result is kept and the step is not re-run.
- If the execution is still running, it is closed as timed_out / `worker_lost`.
- If there is no execution row, the plugin never started, so the step is retried.

Recovery runs at the start of every graph pass, including the first one at startup.

**Controls.** `cancel_run`, `pause_run`, `resume_run`, `retry_run` and `reconcile_step`.
`retry_run` re-queues only failed, uncertain and cancelled steps, plus the dependents that
were skipped or cancelled because of them. Fences keep increasing across retries.

**Budgets.**

- `max_steps` and `max_wall_seconds` are checked when steps are claimed.
- `max_cpu_seconds` and `max_ai_calls` are checked after each step.

When a budget runs out, the engine records `budget_exhausted` and the run fails.

**Events.** Every section 7 engine event, plus `step_cancelled` (an addition).

### Runner and worker

`run_graph_step` (task_runner.py):

- records the engine-level ledger entry for plugins with side effects;
- resolves the input refs `step:<key>[.path]` and `$first`;
- runs the step inside `python_only_scope` and binds the trace context;
- passes `Hooks.cancelled` to the executor. After a cancel it waits 5 s, then abandons the
  execution.

Worker (app/workers/orchestrator.py):

- `run_once` runs `legacy_pass` and then `graph_pass`. `graph_pass` recovers expired leases
  first, then claims.
- The `main` loop uses `GraphPool`: a bounded number of steps run at once, each with its own
  heartbeat.
- On SIGTERM it waits `ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS` (an environment variable, default
  20), then releases the leases (`lease_released`). A released attempt does not count
  toward the step's attempts.

## Tests

| Suite | Tests |
|---|---|
| `tests/test_workflow_conditions.py` (pure) | 52 |
| `tests/test_workflow_compiler.py` (pure) | 40 |
| `tests/test_graph_engine_db.py`: parallelism, max_parallel, conditions, fan-out/fan-in, foreach bounds, retry backoff, uncertain, failure policies, budgets, python-only enforcement, traces, controls | 20 |
| `tests/test_graph_smoke_db.py` | 1 |
| `tests/test_graph_ledger_db.py`: ledger protocol, uncertain, reconcile done / not_done, `record_side_effect` wiring | 11 |
| `tests/test_graph_fencing_db.py`: late result discarded, finished execution kept after worker loss, unstarted step retried, fenced checkpoints, release | 5 |
| `tests/test_graph_demos_db.py`: demos A, B and C on the real catalogue | 6 |
| `tests/test_recovery_demo_d.py`: real SIGKILL, SIGSTOP and SIGTERM of worker processes, and `docker kill` of a worker container | 4 |

Final run, after cherry-picking 9a4ef48 and recreating the test database: the suites above
together with the existing touched suites (`test_plugins_demos_db`, `test_plugins_demos_unit`,
`test_orchestrator_tasks_api_db`, `test_orchestrator_tasks_db`, `test_orchestrator_tasks`,
`test_plugins_executor_db`, `test_plugins_orch_db`, `test_plugins_catalogue_db`,
`test_plugins_registry_db`, `test_plugins_api_db`, `test_orchestrator_registry`,
`test_plugins_runtime_unit`, `test_plugins_library_unit`).

Result: **637 passed, 1 failed** (352 s).

The one failure is
`test_plugins_registry_db.py::test_lifecycle_moves_are_enforced_and_audited`
(`IllegalLifecycleMove validated -> approved` for `test.generated.summarise`). It fails the
same way on 9a4ef48 without this branch. It is not caused by this workstream, and this
workstream does not touch `registry.py`.

A repeat Demo D run measured: SIGKILL 20.3 s, SIGSTOP 19.17 s, SIGTERM 6.14 s, container
kill 20.09 s.

The demo tests run under `forbid_model_calls()` and assert that:

- no model call is made and no `ai.usage` row is written;
- `budget_used.ai_calls` is 0;
- every execution succeeded and carries its step's fence and worker id;
- every step has a complete event chain (claimed, started, finished, succeeded), or a
  `step_skipped` event;
- the artifact step produced exactly one committed ledger row and one artifact;
- domain results match values computed independently from the fixtures:
  - EUR minimum and premium per category;
  - the flight sets under each filter;
  - the data-driven `issues` branch;
  - daily candles;
  - skipping the research branch when the candle series is invalid.

## Measurements

| What | Measured |
|---|---|
| Three independent 1.0 s steps, `max_parallel` 3 | The three executions overlapped: they spanned 1.04 s, and the whole run took 1.44 s. Run sequentially they would take at least 3 s |
| Demo A, a level of 4 parallel steps | 3 were claimed in one claim transaction (max_parallel 3); the 4th was claimed in the next pass |
| Demo D, SIGKILL during the work phase (lease 15 s) | Kill to `lease_expired`: 13.85 s. Kill to run succeeded: 20.27 s. The resumed attempt took 6.09 s, all of it the 6 s work phase, which a checkpoint cannot shorten |
| Demo D, SIGSTOP and takeover | Stop to the run finishing on the second worker: 19.34 s. After SIGCONT the stopped worker's result was discarded by fencing |
| Demo D, SIGTERM (grace 1 s) | SIGTERM to `lease_released`: 6.15 s (the 1 s worker grace plus the 5 s cancel grace, because `Hooks.cancelled` is not honoured yet) |
| Demo D, `docker kill` of a worker container | Kill to run succeeded: 19.79 s |
| Cancelling a run whose step is running in-process | 6.12 s (1 s poll plus the 5 s cancel grace) |

The lease length dominates recovery time. The minimum `ORCH_STEP_LEASE_SECONDS` is 15 and the
default is 60, so with the defaults expect about 60 s plus whatever work remains.

**Container variant of Demo D.** The test creates and removes its own container
(`p3-engine-demo-d-*`) from the local `python:3.12-slim` image; it never pulls an image. The
container runs with:

- `--read-only`, `--cap-drop ALL`, `no-new-privileges`, a non-root user;
- `--memory 256m --cpus 0.5 --pids-limit 64`;
- the worktree and site-packages mounted read-only;
- `--network host`, because the test database listens only on 127.0.0.1.

No production container is involved. The test is skipped when docker or the image is
missing.

## Limitations and debt

- **`Hooks.cancelled` is not honoured yet.** The engine passes it to the executor, but the
  executor ignores it (workstream A). Until it does, cancel and shutdown wait
  `CANCEL_GRACE_SECONDS` (5 s) before abandoning the execution. The thread running an
  in-process handler cannot be interrupted at all: the engine closes the execution as
  cancelled and fences off any later result, but a worker that is shutting down still
  waits for such threads to end.
- **Execution columns are filled by the engine for now.** The engine sets `worker_id`,
  `fence`, `queued_at` and `queue_ms` in the executor's `started` / `finished` hooks, inside
  the executor's transaction. If the executor sets them itself later, the hooks keep the
  executor's values.
- **CPU accounting.** CPU time is only what the executor reports (thread rusage for
  in-process plugins). There is no per-execution `cpu_ms`. NULL means not measured.
- **No approvals in graph runs.** The compiler rejects `approval_required` plugins.
- **Budgets on retry.** `budget_used` keeps accumulating across `retry_run`.
- **Uncertain side effects.** If a non-atomic side effect's attempt dies between `begin`
  and `commit`, the effect becomes `uncertain`. By design, only an operator's
  `reconcile_step` unblocks it.
- **Publishing v2 over HTTP.** Graph runs are started through the service layer
  (`workflows.start_run`). Publishing v2 versions over HTTP needs the API to accept v2
  (workstream F).

## Requests to other workstreams

**A (sandbox / executor)**

- Honour `Hooks.cancelled`: stop the work and finish the row as `cancelled`.
- Persist `ExecutionRequest.worker_id`, `fence` and `queued_at` in the executor itself.
- Report `cpu_ms`.
- Keep the guarantee that the `running` row is committed before the handler runs. Recovery
  relies on it: no row means the plugin never started.

**Lead / contract owner**

- Please review the minimal, additive change to `app/plugins/contract.py`:
  - the `STEP_SERVICES` contextvar and `LEDGER_KINDS`;
  - `record_side_effect` forwards to the ledger when a `key` is given;
  - new `last_checkpoint`, `checkpoint()` and `side_effect_once()`.
- Consider adding `ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS` to Settings. For now it is read from the
  environment.

**F (API / Astra)**

- For runs with `engine == 'graph'`, the runtime API should call `graph_store.cancel_run`,
  `pause_run`, `resume_run`, `retry_run` and `reconcile_step`. `task_store`'s cancel, pause
  and resume already delegate to the graph versions.
- Publish definitions through `workflows.parse_definition`, so v2 is accepted.
- Expose, per step, `status`, `skip_reason`, `fence` and `checkpoint_seq`, and the ledger
  rows (`side_effects.for_task`).

**D+E (policy / AI)**

- Make every model entry point call `python_only.check_model_call_allowed`. The engine
  registers a violation listener and fails the step with `python_only_model_call`.

**All workstreams**

- Another workstream overwrote the shared scratchpad `env.sh` during this work. Keep
  environment files in your own directory. This workstream uses `engine-ws-bc/env.sh`, with
  the database on port 55522 and Redis on 56522.

## Migrations

No schema change was needed beyond 0045 and the lead's fix. The reserved revision 0048 is
untouched and is still a no-op.
