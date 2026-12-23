# Phase 3 workstream F: runtime API, execution observability, retention

Branch `p3/api` (worktree `/home/svskhd8/work/p3-api`), based on `feat/phase3-runtime`
f0aed39 (foundation 0045, workstream A sandbox, workstreams B+C graph engine). No push, no
deploy, no production access. The retention job is **off by default**
(`RETENTION_CLEANUP_ENABLED=false`).

Measurements come from the throwaway test stack: PostgreSQL 17 (`p3-api-pg`, `--cpus 1
--memory 768m`, port 55524), Redis 7 (`p3-api-redis`, port 56524), 4-core host, tests under
`nice -n 15`.

## What was built

| Piece | File | Notes |
|---|---|---|
| Runtime API | `app/api/v1/runtime.py` (router registered in `app/api/router.py`) | PHASE_3_CONTRACTS.md section 8, all under `/api/v1/runtime`, UI module `runtime` |
| Response / request models | `app/schemas/runtime.py` | Field names = section 8; optional additions listed below |
| Control idempotency | `app/models/runtime.py`, revision **0049** | `orch.control_requests`, unique (user, Idempotency-Key) |
| Per-run AI attribution, runtime stats | `app/plugins/metrics.py` (`run_ai_usage`, `runtime_stats`) | From `ai.usage` / `plugins.executions` only |
| Observatory additions | `app/api/v1/observatory.py`, `app/schemas/plugins.py` | Additive optional fields; Phase 2 shapes unchanged |
| Trace content from execution rows | `app/plugins/exec_trace.py` (new) + 4 hook calls in `app/orchestrator/task_runner.py` | See "Engine / executor changes" |
| v2 publish over HTTP | `app/api/v1/workflows.py`, `app/schemas/plugins.py` | `POST /api/v1/workflows/{id}/versions` accepts v1 or v2 |
| Retention | `app/services/runtime_retention.py`, task `runtime_retention` in `app/workers/scheduler.py` | Gated, batched, bounded, protective |

### Runtime API

| Method | Path | Notes |
|---|---|---|
| GET | `/runs` | `workflow_id?`, `status?` (task vocabulary, else 422), `limit` 1..100 (default 20), `offset`. Newest first. Graph **and** sequential orch tasks (including ad-hoc tasks). Owner-scoped; an admin sees every owner's runs (no `all` flag) |
| GET | `/runs/{run_id}` | `RuntimeRunDetail` |
| GET | `/runs/{run_id}/events` | `after_id?`, `limit` 1..500 (default 200). `{items, last_id}`, ids ascending |
| POST | `/runs/{run_id}/pause` · `/resume` · `/cancel` | body `{reason?}` optional |
| POST | `/runs/{run_id}/retry` | body `{step_keys?}` optional |
| POST | `/runs/{run_id}/steps/{step_id}/reconcile` | `{decision: done\|not_done, note?}`, admin |
| GET | `/workflows/{workflow_id}/versions/{version}/graph` | `{nodes, edges, levels, plan_sha256}` (+ `workflow_id`, `version`, `schema_version`) |

Rules:

- **Ownership.** As in the observatory: a run the caller may not see is **404** on every
  endpoint (never 403). Signed out: 401.
- **Mutations.** Session cookie + `x-csrf-token` (403 without) + `Idempotency-Key` header
  (8..128 chars, 422 without). The key is recorded in `orch.control_requests` in the same
  transaction as the control. A replay of the same request (same action, run, step, body)
  returns 200 with the run as it is now, header `Idempotent-Replayed: true`, and does not act
  again. The same key for a different request is **409 `idempotency_conflict`**. A refused
  control (409 / 422 / 404 from the engine) is rolled back with its key, so the same request
  may be sent again.
- **State conflicts: 409 with `detail.code`.** `task_finished` (pause / resume / cancel of a
  finished run; the API refuses a cancel of a finished run instead of silently returning it),
  `not_retryable` (retry of a run that is not failed/cancelled, or none of the named steps
  failed), `not_uncertain` (reconcile of a step that is not uncertain), `sequential_run`
  (retry / reconcile of a legacy run), `idempotency_conflict`, `plan_missing` (graph of a v2
  version without a plan). 422 `unknown_step_key` for retry of a key the run does not have.
- **Reconcile** is admin-only: 403 `admin_required` for a non-admin who can see the run (the
  owner), 404 for one who cannot.
- **Engines.** Graph runs call `graph_store.pause_run / resume_run / cancel_run / retry_run /
  reconcile_step`. Sequential runs call `task_store.pause_task / resume_task / cancel_task`
  (unchanged Phase 1/2 behaviour); retry and reconcile answer 409 `sequential_run`.
- **Free text.** The cancel `reason` and the reconcile `note` go to the audit log
  (`runtime_run_<action>` events) only. The trace keeps the code `cancelled_by_user`
  (section 7: id-only event detail).

### Where every value comes from

| Field | Source |
|---|---|
| run fields | `orch.tasks` |
| `python_only` | `orch.tasks.python_only` for graph runs; **null** for sequential runs (they have no such enforcement: not recorded) |
| `budget`, `budget_used` | `orch.tasks.budget` / `budget_used` for graph runs; null for sequential runs |
| `step_counts` | `count(*)` of `orch.task_steps` by status, every step row (foreach children included) |
| `ai_calls` | count of `ai.usage` rows whose `run_id` is the run or whose `execution_id` is one of the run's executions (the observatory attribution). No row = measured 0 |
| `ai_tokens` | sum of `input_tokens + output_tokens` over those rows; **null** when any of them has `tokens_known = false` |
| step identity / graph / timing / `checkpoint_seq` / `fence` | `orch.task_steps` |
| step `queue_ms` | `started_at - ready_at` of the step when both exist, else null |
| step execution and resource fields (`isolation`, `python_only`, `execution_id`, `artifact_refs`, `duration_ms`, `cpu_ms`, `peak_memory_bytes`, `resource_source`, `worker_id`, `sandbox_id`, `policy_violations`, `error_class`, `execution_status`) | the step's current `plugins.executions` row: the one the engine recorded on the step (`output.execution_id`), else the newest execution started in the current attempt (`started_at >= step.started_at`). A step that has not started (or was re-queued by a retry and not started again) has none, and every one of these fields is **null** |
| `edges` | graph: `depends_on` of top-level steps (foreach iterations are not nodes in `edges`; they carry `parent_key` and `iteration_index`). Sequential: the chain `1 -> 2 -> ...` |
| `side_effects` (addition) | `orch.side_effects` of the run (ids, kind, status, fence; never the result) |
| events | `orch.task_events`, the observatory `TraceEventOut` shape |
| graph | `orch.workflow_versions.plan` (`levels`, `edges`, `steps` as `nodes`) and `plan_sha256`. A v1 version has no plan: the graph is synthesized from its definition (one step per level, a chain), `plan_sha256` null, `schema_version` 1 |

Nothing is estimated and nothing unmeasured is turned into 0 (`peak_memory_bytes` of an
in-process execution is null, as workstream A records it).

Optional additions beyond section 8 (compatible extension by optional fields): run detail
`side_effects[]`; step `fence`, `worker_id`, `sandbox_id`, `policy_violations`,
`error_class`, `execution_status`; graph `workflow_id`, `version`, `schema_version`.

### Observability (brief, workstream F)

Audit of what each execution records, and where the API exposes it:

| Item | Recorded in | Exposed by |
|---|---|---|
| workflow id + version, run id, step id | `plugins.executions`, `orch.tasks`, `orch.task_steps`, events | runtime detail, observatory |
| plugin id + version | executions, steps, events | both |
| worker identity | `executions.worker_id` (executor), event `actor`, finished-event detail | runtime step `worker_id`, observatory executions |
| sandbox identity | `executions.sandbox_id` (executor), `sandbox_finished` event (new) | step `sandbox_id`, observatory |
| execution mode / isolation | `executions.isolation`, finished-event detail, `sandbox_started` | step `isolation`, observatory `isolation` (+ filter), analytics `runtime.by_isolation` |
| dependency info | `task_steps.depends_on`, `trigger_rule`, `condition`, plan | step fields, `edges`, graph endpoint |
| queue duration | step `ready_at`/`started_at`; `executions.queued_at`/`queue_ms` | step `queue_ms`; observatory `queue_ms`, analytics queue p50/p95 |
| execution duration | `executions.duration_ms` | step `duration_ms` |
| CPU | `executions.cpu_ms` (rusage for in-process, supervisor for sandbox) | step `cpu_ms`; analytics `cpu_ms_total` + unmeasured count |
| peak memory | `executions.peak_memory_bytes` (sandbox only) | step; analytics max + unmeasured count |
| retry attempts | `task_steps.attempt/max_attempts`, `executions.attempt`, `step_retry` events | step `attempt`, `max_attempts`; events |
| timeout events | execution status `timed_out`, `step_failed` / `step_uncertain` with code | step `error_code`, `execution_status`; analytics `timed_out` |
| cancellation events | `cancel_requested`, `step_cancelled`, `cancel_propagated`, execution status `cancelled` | events; analytics `cancelled` |
| security policy violations | `executions.error_class/policy_violations`; `policy_violation` event (engine for python-only, **new** for sandbox violations) | step `policy_violations`; observatory `policy_violation_count` / detail `policy_violations`; analytics |
| isolation refusals | execution `refused` + `isolation_unavailable`; `isolation_refused` event (**new**) | analytics `isolation_refused`; events |
| approval events | `task_steps.approval_request_id`, approval events of sequential steps | step `approval_request_id` (link to `/api/v1/approvals`) |
| checkpoint info | `task_steps.checkpoint_seq/checkpoint_at`, `checkpoint_saved` events | step `checkpoint_seq`; events |
| artifact refs | `executions.artifact_refs` (`artifact:<id>`), `artifact_sha256` | step `artifact_refs`; observatory detail `artifact_sha256` |
| final status | step / task / execution status | everywhere |

Observatory additions (all optional, Phase 2 fields untouched): execution summary
`isolation`, `worker_id`, `sandbox_id`, `fence`, `queue_ms`, `cpu_ms`, `peak_memory_bytes`,
`resource_source`, `policy_violation_count`; execution detail `queued_at`, `policy_digest`,
`policy_violations`, `artifact_sha256`; `GET /executions?isolation=`; analytics `runtime`
block (`by_isolation`, `by_resource_source`, `policy_violation_executions`,
`isolation_refused`, `cancelled`, `timed_out`, `queue_p50_ms`, `queue_p95_ms`,
`queue_unmeasured`, `cpu_ms_total`, `cpu_unmeasured`, `peak_memory_max_bytes`,
`peak_memory_unmeasured`). Sums and percentiles cover measured rows only; the unmeasured
counts are reported separately, never folded into 0.

### Engine / executor changes (minimal, additive; please review)

The known gap from the engine notes ("executor should persist worker_id / fence / queued_at
itself and report cpu_ms") is **already closed** on the base: the executor's insert writes
`worker_id`, `fence`, `queued_at`, `queue_ms`, `policy_digest`, `artifact_sha256`, and the
finish writes `isolation`, `sandbox_id`, `cpu_ms`, `peak_memory_bytes`, `resource_source`,
`policy_violations`. The engine's `stamp()` only fills what is still empty. Verified on real
graph runs (`test_graph_run_detail_matches_durable_rows`). No executor change was made.

What was missing was on the **trace**: section 7 lists `sandbox_started`,
`sandbox_finished` and `isolation_refused`, and sandbox policy violations had no event; the
launcher only logs `sandbox_finished` to its own log. Change (in B+C's
`app/orchestrator/task_runner.py`, 4 call sites + one helper, nothing removed):

- `_finished_detail` (used by both the legacy and the graph `plugin_execution_finished`)
  now also carries the measured accounting (`isolation`, `worker_id`, `sandbox_id`,
  `fence`, `queue_ms`, `cpu_ms`, `peak_memory_bytes`, `resource_source`,
  `policy_digest`); an unmeasured value is absent, never 0;
- the started / finished executor hooks (legacy and graph) append the events
  `exec_trace.started_events(row)` / `finished_events(row)` derive from the row, in the
  executor's transaction: `sandbox_started` (isolation is not inproc), `sandbox_finished`
  (has a sandbox id), `isolation_refused` (error class `isolation_unavailable`),
  `policy_violation` (error class `policy_violation` or a non-empty `policy_violations`,
  except `python_only_model_call`, which the engine already records).

### Retention

`app/services/runtime_retention.purge_history`, run by the scheduler task
`runtime_retention`. The job `runtime-retention` (cron `47 3 * * *`, scheduler timezone) is
registered only when `RETENTION_CLEANUP_ENABLED` is true, and the task is a no-op while the
flag is off. Settings used: `PLUGINS_EXECUTION_RETENTION_DAYS` (180),
`ORCH_TASK_RETENTION_DAYS` (365), both already in the lead's Phase 3 config block.

- Deletes executions finished before the execution cutoff, then finished runs (with their
  steps, events and control requests, by FK cascade) finished before the run cutoff.
- Protected: a running or unfinished execution; any execution of a non-terminal run; any
  execution referenced by a `pending` / `uncertain` ledger row, or whose run has one; any
  non-terminal run; a run that still has an execution (executions go first, so a run never
  orphans them); **a run with any ledger row** (so `orch.side_effects.task_id` never turns
  NULL: the ledger is audit).
- Never touched: `orch.side_effects`, `audit.*`, approvals, `ai.usage` (no FK from them is
  followed; `ai.usage` has no FK to runs or executions).
- Batched: `batch_size` (500) ids per transaction, selected `FOR UPDATE SKIP LOCKED`;
  bounded: `max_batches` (20) per table per run; `more_pending` says a bound was hit. Counts
  are logged (`runtime_retention` log event) and returned as the job result.
- Grants: DELETE on `orch.tasks` / `task_steps` / `task_events` comes from 0038 (schema-wide,
  plus default privileges) and on `plugins.executions` from 0041. The cascade to
  `orch.control_requests` runs as the table owner. So 0049 needs no DELETE grant.
- `executor.purge_old_executions` (Phase 2, never scheduled) is left as it was; the new job
  supersedes it.

### Revision 0049

- `orch.control_requests` (id identity, user_id, idempotency_key, task_id FK CASCADE,
  step_id, action CHECK, request_digest CHECK length 64, created_at; unique (user_id,
  idempotency_key); index on task_id). Grants with the 0041/0045 role discovery: app role
  SELECT, INSERT (UPDATE and DELETE revoked), read-only role SELECT.
- Indexes for retention: `ix_plugin_executions_finished (finished_at) WHERE finished_at IS
  NOT NULL` and `ix_orch_tasks_finished (finished_at) WHERE status IN (terminal)`. They are
  declared in the migration only; **lead**: mirror them in `app/models/{plugins,orch}.py`
  `__table_args__` if you want the metadata to match.
- Upgrade, downgrade to 0048 and upgrade again pass on PostgreSQL 17. Grant block checked
  with two scratch roles (app-like and read-only) in the throwaway DB.

### v2 over HTTP

- `POST /api/v1/workflows/{id}/versions` takes `WorkflowDefinition | WorkflowDefinitionV2`
  (the same split `workflows.parse_definition` makes: `schema_version: 2` selects v2) and
  calls `workflows.create_version`, which compiles v2 (a cycle, bad ref, unbounded foreach,
  ... is 422 with the compiler's code). `WorkflowVersionOut.definition` is the union, plus
  `schema_version` and `plan_sha256` (additive).
- `RunStartIn.inputs` is now `dict[str, Any]`: v1 keeps `{step_key: {name: value}}` (the
  endpoint answers 422 `invalid_inputs` when a v1 override is not an object), v2 takes the
  run inputs `{name: value}`.

## Answers to the Astra (workstream G) assumptions

1. **Graph path**: confirmed, `/api/v1/runtime/workflows/{workflow_id}/versions/{version}/graph`.
   `levels` is `string[][]` of step keys. `nodes` are the plan steps: `key`, `level`,
   `plugin` (`id@version`), `plugin_checksum`, `depends_on`, `trigger_rule`, `on_failure`,
   `has_condition`, `foreach`, `retry`, `timeout_seconds`, `idempotent`, `side_effect`. A v1
   version answers a synthesized chain (`key`, `level`, `plugin`, `depends_on`) with
   `plan_sha256: null` and `schema_version: 1`.
2. **Events page**: confirmed. Ids are integers, ascending. `last_id` is the last id returned;
   on an empty page it is the `after_id` sent, and null only when no `after_id` was sent and
   the run has no event. Without `after_id` it starts at the beginning. `items.length ===
   limit` means more may follow (default limit 200, max 500).
3. **Summary fields**:
   - `step_counts` is `{status: count}` over every step row (iterations included).
   - `ai_calls` is always an integer (a count of durable rows; no rows = 0, which is a
     measurement). `ai_tokens` is an integer or null (null when any call's tokens are
     unknown).
   - `python_only` is a boolean for graph runs and **null for sequential runs**.
   - **`budget` and `budget_used` do NOT share keys.** `budget` is the definition's budget
     with only the keys that were set: `max_steps`, `max_cpu_seconds`, `max_wall_seconds`,
     `max_ai_calls`. `budget_used` is the engine's counters: `steps`, `cpu_ms`, `ai_calls`
     (there is no wall-time counter; derive it from `created_at`). Pair them as
     `steps`/`max_steps`, `cpu_ms`/`max_cpu_seconds * 1000`, `ai_calls`/`max_ai_calls`. Both
     are null for sequential runs. The UI's "every key Aureon sends" rendering will show the
     two objects side by side unpaired unless it maps them.
4. **Steps**:
   - `artifact_refs` is `string[]` (`artifact:<uuid>`, ids from the executor), or null when
     the step has no execution. They are not same-origin paths, so the UI shows them as text.
   - Iteration steps carry `parent_key` and `iteration_index` and are not nodes in `edges`:
     confirmed.
   - `steps[].id` is the `{step_id}` reconcile takes, and trace events' `step_id` matches it:
     confirmed.
   - Sequential steps: `key` is the ordinal as a string (`"1"`, `"2"`), `depends_on` is the
     previous step, `trigger_rule` and `checkpoint_seq` are null, `queue_ms` is null (no
     `ready_at`).
5. **Controls**: every control returns the updated `RuntimeRunDetail`: confirmed. A state
   conflict is 409 with `detail.code` (codes above); non-admin reconcile is 403. Pause /
   resume / cancel work for sequential runs; retry / reconcile there are 409
   `sequential_run`. Backend differences from the UI's enabling rules, both harmless:
   retry is also accepted for a **cancelled** graph run; pause and resume are no-ops (200)
   when already in that state. A replay with the same key answers 200 and the header
   `Idempotent-Replayed: true`.
6. **Run listing**: confirmed: `status` takes the task vocabulary (anything else 422) and the
   answer is `Page{items,total,limit,offset}`. Legacy sequential runs and ad-hoc orch tasks
   are listed too, with `engine: "sequential"`. An admin sees all owners by default.

`openapi.json`: all nine paths are served with typed responses (`$ref` models), the
`Idempotency-Key` header on every POST, and `RuntimeEdge` with properties `from` / `to`
(`test_openapi_serves_the_runtime_paths_typed`), so the `RuntimePaths` swap can proceed.

## Tests and results

New suites (PostgreSQL 17 `p3-api-pg`, Redis `p3-api-redis`):

| Suite | Tests | What it proves |
|---|---|---|
| `tests/test_runtime_api_unit.py` | 7 | Response / request models carry exactly the section 8 fields (+ listed additions); unmeasured numbers are nullable; `RuntimeEdge` serialises as `from`/`to`; `levels` is `string[][]`; events reuse `TraceEventOut` |
| `tests/test_runtime_api_trace_unit.py` | 4 | Trace accounting leaves unmeasured values out (a measured 0 stays 0); `sandbox_started` / `sandbox_finished` / `isolation_refused` / `policy_violation` derivation; codes only; no duplicate of the engine's python-only violation |
| `tests/test_runtime_api_db.py` | 10 | A real graph run (v2 published over HTTP, started over HTTP, executed by the worker's `run_once` with `tests/graph_kit.py` plugins): every step field equals the `orch.task_steps` / `plugins.executions` row, `queue_ms = started_at - ready_at`, nulls before execution and for the skipped step, `peak_memory_bytes` null for in-process (never 0), `ai_calls`/`ai_tokens` 0; graph endpoint levels/edges equal the plan; list filters, paging, 422 on bad status/limit, owner scope (404 not 403), admin sees all, 401 signed out; event cursor paging in pages of 4 incl. the empty page (`last_id` = cursor) and the accounting in `plugin_execution_finished`; controls on a graph run: CSRF 403, missing key 422, idempotent replay (acted once), key reuse 409, pause blocks claims, resume, 409 `not_retryable` / `task_finished`, cancel reason audited not traced, retry of a cancelled run finishes it, failed controls forget their key; reconcile: 422 bad decision, 403 owner non-admin, 409 `not_uncertain`, 404 unknown step, done -> ledger `reconciled_done`, replay acts once, effect happened once; legacy sequential run: shape, pause/resume, 409 `sequential_run` for retry/reconcile, `task_finished` cancel, v1 graph; v2 publish rejects a cycle (422 `cycle`), non-admin 403, bad schema_version 422; AI attribution (run id and execution id; unknown tokens -> null); observatory additions keep Phase 2 shapes; OpenAPI serves the nine paths typed with `Idempotency-Key` |
| `tests/test_retention_db.py` | 4 | Gate off deletes nothing; job registered only when enabled, task no-op when off; protection rules (recent rows, unexpired executions, non-terminal runs, running executions, open ledger by execution or run, committed ledger keeps its run) and nothing outside scope deleted (ledger count, `ai.usage`, audit unchanged; cascade removes only the purged run's steps/events/control requests); batching 3 x 2 per pass with `more_pending`, resumes to empty |

Result: **25 passed** (62.6 s).

Existing suites run with these changes (targeted, `nice -n 15`):
`test_plugins_api_db`, `test_orchestrator_tasks_api_db`, `test_orchestrator_tasks_db`,
`test_orchestrator_tasks`, `test_ui_manifest`, `test_ui_manifest_db`, `test_route_auth`,
`test_plugins_review_unit`, `test_plugins_executor_db`, `test_plugins_orch_db`,
`test_plugins_demos_db`, `test_plugins_demos_unit`, `test_plugins_runtime_unit`,
`test_graph_engine_db`, `test_graph_smoke_db`, `test_graph_ledger_db`,
`test_graph_fencing_db`, `test_graph_demos_db`, `test_workflow_compiler`,
`test_workflow_conditions`, `test_agents`, `test_news_unit`, `test_repairs_unit`,
`test_github_unit`, `test_mt5_unit`, together with the new suites: **519 passed** (479 s).
Then `test_sandbox_executor_db` and `test_migrations_rollback` (the rollback drill, which
includes 0049 down and up): **15 passed, 4 skipped** (the Docker sandbox cases, skipped
without `SANDBOX_TEST_DOCKER`).

Not run: `test_recovery_demo_d.py` (process kills and a worker container; untouched code
paths apart from the extra event in the finished hook), the full backend suite (lead).

ruff (latest, `/home/svskhd8/work/venv-ruff`): `ruff check` and `ruff format --check` clean on
`app`, `alembic` and the new tests.

## Limitations

- The derived trace events (`sandbox_started`, `sandbox_finished`, `isolation_refused`,
  sandbox `policy_violation`) are covered by unit tests on the derivation and by the hook
  wiring being exercised on every in-process run; no end-to-end sandbox run was made here
  (no Docker sandbox container was started by this workstream; workstream A covers the
  sandbox path).
- `ai_tokens` counts input + output tokens; cache read/write tokens are not added.
- Runs with any side-effect ledger row are kept by retention indefinitely (by design, audit).
- The step's "current execution" for a step re-queued by retry but not yet started is none:
  its resource fields are null until the new attempt starts, even though older executions
  exist (they stay visible in the observatory and the trace).
- Control requests are idempotent per user; an admin acting on a user's run uses the
  admin's own key space.
- No load test: list queries use the existing `ix_orch_tasks_owner_created` and group-by
  queries per page (≤ 100 runs).

## Requests to other workstreams

- **Lead**: review the additive change to `app/orchestrator/task_runner.py` (B+C area,
  finished) and `app/models/__init__.py` (one import). Mirror the two 0049 indexes in the
  models if wanted. `app/schemas/plugins.py` / `app/api/v1/workflows.py` changed for v2 over
  HTTP (asked by the engine notes).
- **Lead / B+C**: `budget` vs `budget_used` key mismatch (answer 3); consider having the
  engine also record a `wall_ms` counter.
- **G (Astra)**: map `budget_used` keys to `budget` keys (answer 3); render `artifact_refs`
  as text; regenerate types from `openapi.json` (TODO(phase3-openapi)).
- **A (sandbox)**: the launcher's `sandbox_finished` stays a log line; the durable trace
  event now comes from the execution row (no change needed from A).
