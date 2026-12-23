# Phase 3: the workflow engine

Phase 3 extends the existing orch engine (`orch.tasks` / `orch.task_steps`) with deterministic DAG execution. It does not add a second engine.

Related documents:
- Design detail: `PHASE_3_CONTRACTS.md` sections 6 and 7.
- Handover notes: `phase3-notes/engine.md`, `phase3-notes/wire.md`.

**No AI is used for scheduling, dispatch, retries, dependency resolution, conditions or execution.**

## 1. Two engines, one table set

`orch.tasks.engine` selects the path:

| `engine` | Definitions | Code path | Behaviour |
|---|---|---|---|
| `sequential` | v1 (Phase 1/2 workflows, `/api/v1/orchestrator/tasks`) | `task_store.claim_due`, `recover_expired`, `legacy_pass` | **unchanged** from Phase 2 |
| `graph` | v2 (`schema_version: 2`) | `graph_store`, `task_runner.run_graph_step`, `GraphPool` | new in Phase 3 |

The worker loop runs `legacy_pass` and then fills the `GraphPool`. Each graph step runs with its own lease heartbeat.

## 2. Definition (v2)

```json
{"id": "demo.products_parallel", "schema_version": 2, "python_only": true,
 "max_parallel": 3, "budget": {"max_steps": 20, "max_ai_calls": 0},
 "inputs_schema": {...},
 "steps": [
   {"key": "load", "plugin": "data.json.parse@1.0.0", "inputs": {"text": "$input.text"}},
   {"key": "stats", "plugin": "analysis.stats.summary@1.0.0",
    "depends_on": ["load"], "input_refs": {"rows": "step:load.rows"},
    "when": {"op": "gt", "args": [{"ref": "step:load.count"}, 0]},
    "trigger_rule": "all_success", "on_failure": "fail_run",
    "retry": {"max_attempts": 3, "backoff_seconds": 2, "max_backoff_seconds": 60}},
   {"key": "per_item", "plugin": "...", "foreach": {"items": "step:load.rows", "max_items": 32}}
 ]}
```

- **Plugins:** each step pins an exact version (`id@x.y.z`); ranges and "latest" are refused.
- **Dependencies and inputs:** `depends_on` builds the DAG. `input_refs` takes typed values from upstream outputs (`step:<key>[.path]`, `$first`).
- **Conditions (`when`):** a declarative JSON AST with the operators `eq ne gt gte lt lte and or not in exists len`.
  - Limits: depth ≤ 8, ≤ 64 nodes, strings ≤ 256.
  - The evaluator is total and side-effect free: no eval, exec, compile or regex.
  - A bad condition skips the step with `condition_error`; it never raises.
- **Trigger rules:** `all_success` (default), `none_failed`, `all_done`.
- **Bounded iteration (`foreach`):** fan-out into children `key[i]` up to `max_items`, which is ≤ `ORCH_FOREACH_MAX_ITEMS`. A reference to the parent fans back in as the list of the children's outputs.
- **`on_failure`:** `fail_run` cancels pending steps; `continue` tolerates the failure, and it is recorded.

## 3. Compile-time validation (before anything runs)

`app/workflows/compiler.py` is a pure function. It runs at version creation and again at run start, and rejects:
- **Graph shape:**
  - cycles (with the path), unknown, forward and self references, duplicate keys;
  - unbounded or oversized foreach, or a total step count over `ORCH_GRAPH_MAX_STEPS`, counting expansions;
  - conditions over their limits.
- **Schemas:** incompatibility between producer outputs and consumer inputs, checked against the pinned versions' stored JSON schemas.
- **Plugins:**
  - `python_only` runs using AI plugins;
  - pins that are not exact;
  - plugins that require approval;
  - policy refusals at `stage="compile"`;
  - checksum drift against `pinned_checksums`.

The plan has levels, edges, the policy for each step and checksums. Its `plan_sha256` is deterministic. `start_run` recompiles and refuses with 409 `integrity_mismatch` if checksums changed.

## 4. Execution semantics

| Concern | Mechanism |
|---|---|
| Claiming | `claim_ready_steps` locks the run `FOR UPDATE SKIP LOCKED` (several workers are safe). It applies trigger rules and conditions, propagates `upstream_failed` / `upstream_skipped`, enforces `max_parallel` (≤ `ORCH_GRAPH_MAX_PARALLEL`) and the per-user running cap, and respects pause, cancel and budgets. |
| Leases and fencing | Each claim increments `fence`. The heartbeat is `renew_lease`, every `ORCH_STEP_HEARTBEAT_SECONDS`; the lease lasts `ORCH_STEP_LEASE_SECONDS`. Finishes and checkpoints are fenced: a stale worker's result is recorded only as `late_result_discarded`. The execution idempotency key is `graph-<step>-f<fence>`. |
| Checkpoints | `PluginContext.checkpoint()` / `last_checkpoint`, fenced, ≤ 64 KiB, with `checkpoint_seq`. |
| Retries | Phase 2 `should_retry` / `classify_error`. Exponential backoff is capped by `max_backoff_seconds` and `ORCH_RETRY_MAX_BACKOFF_SECONDS`. Permanent failure classes (refusals, invalid input, policy) are never retried. |
| Uncertain outcomes | A non-idempotent step that times out or loses its worker becomes `uncertain`. It blocks its dependents until an admin calls `reconcile` (done or not_done). |
| Side-effect ledger | `orch.side_effects`, with no DELETE grant: `begin` answers proceed, reuse or blocked; then `commit` (fenced), `abort`, `mark_uncertain`, `reconcile`. `side_effect_once(key)` prevents duplicate effects across retries and recovery. |
| Recovery | At the start of every pass, `recover_expired_steps` applies the execution-row rule: a finished execution is kept and the step is not re-run; a running execution is closed as `worker_lost`; no row means the plugin never started, so the step is retried. |
| Partial retry | `retry_run` re-queues only failed, uncertain and cancelled steps and their dependents that were skipped or cancelled because of them. Independent successful steps are never re-run. |
| Cancellation | `cancel_run` sets `Hooks.cancelled`. A sandbox execution's container is killed; an in-process execution is abandoned after a 5 s grace and fenced off. |
| Shutdown | On SIGTERM the worker waits `ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS`, then releases its leases (`lease_released`; a release does not count as an attempt). |
| Budgets | `max_steps` and `max_wall_seconds` are checked at claim; `max_cpu_seconds` and `max_ai_calls` after each step. Exhaustion fails the run with `budget_exhausted`. `budget_used` = `{steps, cpu_ms, ai_calls}`. |
| Python-only | Each step runs in `python_only_scope`. Every model entry point refuses: gateway, providers, Anthropic SDK, Claude CLI and whisper transcription. |
| Revocation | Revoked versions are refused at dispatch. See `phase3-notes/wire.md` for what happens to running executions and dependents. |

## 5. Controls and API

`/api/v1/runtime` (`app/api/v1/runtime.py`):
- **Reads:**
  - runs list and detail;
  - events, paged;
  - the compiled graph of a version.
- **Controls:**
  - pause, resume, cancel and retry;
  - reconcile, which is admin only.
- **Request rules:**
  - every mutation needs CSRF and an `Idempotency-Key`; keys are stored in `orch.control_requests`;
  - owners see only their own runs; admins see all.

The runtime workspace in Astra (frontend branch `feat/phase3-runtime-workspace`) shows real data only.

## 6. Demos (all zero tokens)

| Demo | Shape | Evidence |
|---|---|---|
| A `demo.products_parallel` | a parallel level of 4 steps with `max_parallel` 3 | 3 claimed in one transaction, the 4th in the next pass. EUR min/premium per category match an independent calculation. |
| B `demo.flights_conditional` | conditional branches | the flight sets under each filter, plus the data-driven `issues` branch |
| C `demo.trading_research` | ingest → normalize → parallel stats / structure / indicators → combine → report → store | Daily candles. The research branch is skipped for an invalid series. Exactly one committed ledger row per artifact. No broker, no live trading, no scraping. |
| D recovery | real SIGKILL, SIGSTOP and SIGTERM of worker processes, and `docker kill` of a worker container | SIGKILL 20.3 s, SIGSTOP takeover 19.2 s with the late result discarded, SIGTERM release 6.1 s, container kill 20.1 s (lease 15 s). No duplicate side effects. |

Every demo runs under `forbid_model_calls()`: no `ai.usage` rows, and `budget_used.ai_calls = 0`.

## 7. Measurements

- Three independent 1.0 s steps overlapped within 1.04 s; the whole run took 1.44 s.
- Recovery time is dominated by the lease length. With the default 60 s lease, expect about 60 s plus whatever work remains.

## 8. Limitations

- In-process handler threads cannot be interrupted. A cancelled in-process execution is closed and fenced off, but its thread runs to completion.
- Graph runs reject plugins that require approval.
- `budget_used` accumulates across `retry_run`. There is no wall-time counter in `budget_used`.
- Uncertain side effects need an operator to reconcile them, by design.
- Recovery takes at least one lease period.
