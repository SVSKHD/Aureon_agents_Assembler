# Phase 3 shared contracts (lead-owned)

Phase 3 is built in parallel workstreams. This document fixes the interfaces between them
**before** the work starts. A workstream may extend a contract compatibly, by adding an
optional field. It must not rename, remove or change the meaning of anything here without
going through the lead. Base: `feat/phase3-runtime`, on `main` 9d1edb2 (migration head 0044).

## 1. Non-negotiable rules (from the Phase 3 brief)

- Extend the existing orch engine (`orch.tasks`, `orch.task_steps`, `orch.task_events`). Do
  not build a second orchestration engine. Legacy (`engine='sequential'`) tasks keep the
  Phase 1/2 code path unchanged.
- Reuse the Phase 2 plugin registry, the execution contract (`ExecutionRequest` →
  `ExecutionResult`, `executor.execute`) and the trace (`orch.task_events`,
  `plugins.executions`, `ai.usage` attribution).
- No AI in scheduling, dispatch, retries, dependency resolution, condition evaluation or
  execution. Deterministic code only.
- Never execute imported, generated or untrusted Python in-process. When the isolation a
  plugin requires is unavailable, refuse it (`isolation_unavailable` /
  `isolation_insufficient`). Never downgrade.
- No `eval`, `exec` or `compile` of user or AI input anywhere. Conditions are a declarative
  JSON AST (section 6).
- Do not modify `app/aureon/*` (frozen) or the frozen trading strategies.
- No production access: no deploy, no push, no production DB, no production containers.
  Use throwaway Postgres 17 containers only. Never `git stash` (worktrees share the
  production repository's stash).
- No fabricated metrics. A value that was not measured is NULL and displayed as "unknown".
- Do not activate the 8 existing draft plugins, or any untrusted plugin.

## 2. Schema (migration 0045, lead-owned)

`alembic/versions/20261224_0045_runtime_foundation.py` and `app/models/{orch,plugins}.py`.
Summary (see the migration docstring for details):

| Table | Phase 3 additions |
|---|---|
| `orch.tasks` | `engine` sequential\|graph, `max_parallel`, `budget`, `budget_used`, `python_only`, `plan_sha256`, `cancel_reason` |
| `orch.task_steps` | `step_key` (unique per task), `depends_on[]`, `trigger_rule` all_success\|none_failed\|all_done, `condition`, `on_failure` fail_run\|continue, `foreach`, `parent_step_id` + `iteration_index`, lease `lease_owner`/`locked_until`/`fence`/`heartbeat_at`, `ready_at`, `next_attempt_at`, `checkpoint`/`checkpoint_seq`/`checkpoint_at`, `input_digest`, `skip_reason`, `max_backoff_seconds`; status `uncertain`; `max_attempts` up to 10 |
| `orch.workflow_versions` | `schema_version` 1\|2, `plan`, `plan_sha256` |
| `orch.side_effects` (new) | idempotency ledger: unique `idempotency_key`, status pending\|committed\|uncertain\|reconciled_done\|reconciled_not_done\|aborted; no DELETE grant |
| `plugins.plugin_versions` | lifecycle `pending_approval`; side_effect `stop`; `closure_checksum` (NULL→value once), `artifact_sha256`, `lockfile_sha256`, `sandbox_image`, `policy`, `approval_request_id`; trigger covers the new definition columns |
| `plugins.artifacts` (new) | immutable content-addressed bundles (`sha256` pk, `content` bytea ≤ 2 MiB, `manifest`) |
| `plugins.executions` | status `cancelled`; `isolation`, `worker_id`, `sandbox_id`, `fence`, `queued_at`, `queue_ms`, `cpu_ms`, `peak_memory_bytes`, `resource_source` rusage\|cgroup\|unknown, `policy_digest`, `policy_violations`, `artifact_sha256` |

**Reserved revisions.** Each workstream owns exactly one reserved no-op revision and edits
only that file: 0046 sandbox (A), 0047 policy/lifecycle (D+E), 0048 graph engine (B+C),
0049 observability (F). The chain 0045→0046→0047→0048→0049 is fixed. Do not add other
revisions. An unused reserved revision stays a no-op; the lead squashes or removes it at
integration.

## 3. Sandbox protocol (`app/sandbox/protocol.py`)

`SandboxJob` → `SandboxRunner.run(job, cancelled=Event)` → `SandboxResult`. A job carries
the verified bundle bytes, the entrypoint `module:function`, the input and config, the
`SandboxLimits`, the network, the required `Isolation`, the granted secrets (values, delivered
in the stdin payload, never as environment variables) and labels. A result carries a status
of succeeded / failed / timed_out / cancelled / resource_exhausted / policy_violation /
refused, plus the output, the error code, the isolation actually used, the sandbox id,
`cpu_ms`, `peak_memory_bytes`, `resource_source` and the violations.

- The launcher is the **only** component with container-engine access. It runs as a
  separate compose service (`sandbox-launcher`, profile `sandbox`) on an internal network
  shared only with the orchestrator worker, authenticated with `SANDBOX_LAUNCHER_TOKEN`.
  The API and the workers never see the Docker socket. The launcher builds the container
  configuration itself: callers send limits, never container options.
- Container invariants (asserted by the launcher before every create; tests check the
  created container's inspect output):
  - image = `SANDBOX_IMAGE` only;
  - `NetworkMode: none`;
  - `ReadonlyRootfs`;
  - `CapDrop: ALL`;
  - `no-new-privileges`;
  - the custom seccomp profile;
  - non-root uid 65532;
  - `PidsLimit`, `Memory` = `MemorySwap`, `NanoCpus`;
  - a size-capped `noexec,nosuid,nodev` tmpfs at `/tmp`;
  - no binds, no volumes, no devices, no env secrets;
  - `LogConfig none`;
  - the `aureon.sandbox=1` label.
- The runner does not raise for workload failures. It always removes the container.
  Orphans (containers with the label whose job is gone or past its deadline) are reaped by
  the launcher.

## 4. Execution policy (`app/runtime/policy.py`)

`resolve_policy(version_row, permission, settings=, approved=, python_only=,
available_isolation=)` → `PolicyDecision(policy | None, refusals)`. It is the single
eligibility decision for **every** execution path. Phase 3 replaces
`registry.check_eligible` with it; `check_eligible` stays as a thin wrapper for
compatibility.

Stable refusal codes:
- `lifecycle_<state>`, `permission_denied`, `approval_required`;
- `python_only_ai_plugin`;
- `execution_mode_unavailable`, `sandbox_required`;
- `isolation_unavailable`, `isolation_insufficient`;
- `artifact_missing`, `integrity_mismatch`;
- `network_unavailable`, `filesystem_denied`;
- `secret_not_granted`, `stop_target_out_of_scope`;
- `plugin_revoked`, `policy_unknown_value`.

`ExecutionPolicy.digest()` is stored on `plugins.executions.policy_digest`. Isolation ranks
`inproc` < `runc_hardened` < `runsc`. The minimum for trust `untrusted` is
`SANDBOX_MIN_ISOLATION_UNTRUSTED` (default `runsc`); the minimum for `reviewed` is
`SANDBOX_MIN_ISOLATION_REVIEWED` (default `runc_hardened`).

## 5. Python-only enforcement (`app/ai/python_only.py`)

The engine binds `python_only_scope(...)` around every step of a run with
`tasks.python_only = true`. Every model-call entry point (`ClaudeGateway.call`,
`HttpTextProvider.stream`, the Anthropic SDK message endpoints, `ClaudeCLI.run`) calls
`check_model_call_allowed(label)` first, which raises `PythonOnlyViolation`. The executor
records a violation as `error_class=policy_violation`, `error_code=python_only_model_call`,
plus a `policy_violation` trace event. `python_only` is also checked at compile time: every
pinned plugin must have `ai_usage == "none"`.

## 6. Workflow definition v2 (`app/workflows/definition.py`, `schema_version: 2`)

```jsonc
{
  "schema_version": 2,
  "id": "demo.trading_research",          // orch.workflows.id format
  "title": "…", "description": "…",
  "python_only": true,                     // default true for v2
  "max_parallel": 3,                       // <= ORCH_GRAPH_MAX_PARALLEL
  "budget": {"max_steps": 64, "max_cpu_seconds": 300, "max_wall_seconds": 900, "max_ai_calls": 0},
  "inputs": {"candles_csv": {"type": "string"}},   // run inputs (JSON Schema fragment)
  "steps": [
    {
      "key": "ingest",                      // ^[a-z][a-z0-9_]{0,63}$, unique
      "plugin": "documents.parse.csv@1.0.0",// exact version, always
      "depends_on": [],                     // keys; must form a DAG
      "inputs": {"text": {"$input": "candles_csv"}},          // literal | $input | $ref
      "input_refs": {"rows": "step:normalize.rows"},          // step:<key>[.path] (ancestor only)
      "config": {},
      "when": {"op": "gt", "args": [{"ref": "step:filter.count"}, 0]},  // optional, section 6.1
      "trigger_rule": "all_success",        // all_success | none_failed | all_done
      "foreach": {"items": "step:split.parts", "max_items": 16},  // optional bounded fan-out
      "retry": {"max_attempts": 3, "backoff_seconds": 5, "max_backoff_seconds": 60},
      "timeout_seconds": 120,               // <= 900 (step leases + heartbeat)
      "on_failure": "fail_run"              // fail_run | continue
    }
  ]
}
```

Compile-time rejections (before any run exists): cycles, unknown or forward refs (a ref must
name an ancestor), self dependencies, duplicate keys, unbounded `foreach` (`max_items`
missing or above `ORCH_FOREACH_MAX_ITEMS`), total expanded steps above
`ORCH_GRAPH_MAX_STEPS`, condition depth/size limits, incompatible schemas (the JSON type of a
referenced output path must match the consumer input property type), unpinned plugins,
non-executable plugins, and `python_only` with an AI plugin. The compiled `plan` (topological
levels, edges, pinned plugin checksums) and its sha256 are stored on the workflow version.

### 6.1 Condition language

A JSON AST, evaluated by a total, side-effect-free interpreter:
- node = `{"op": <op>, "args": [...]}` | literal (null/bool/number/string) |
  `{"ref": "step:<key>[.path]"}` | `{"input": "<name>"}`;
- ops: `eq ne gt gte lt lte and or not in exists len`;
- maximum depth 8, maximum nodes 64, string literals up to 256 characters, no regular
  expressions, no arithmetic beyond comparison.

Type errors evaluate to **false** and are recorded on the skip reason (`condition_error`).
They never raise and never run the step.

### 6.2 Execution semantics
- A step is **ready** when every dependency is terminal and its trigger rule is satisfied:
  - `all_success`: every dependency succeeded;
  - `none_failed`: every dependency succeeded or was skipped;
  - `all_done`: every dependency reached any terminal state.
  A ready step whose `when` evaluates false is `skipped` with `skip_reason='condition_false'`.
  A step whose trigger rule can no longer be met is `skipped` with
  `skip_reason='upstream_failed'` or `'upstream_skipped'`.
- Graph steps have **step leases**:
  - a claim increments `fence` and sets `lease_owner` and `locked_until = now + ORCH_STEP_LEASE_SECONDS`;
  - the worker renews the lease every `ORCH_STEP_HEARTBEAT_SECONDS`;
  - a finish is accepted only if `(lease_owner, fence)` still match. Otherwise the result is
    discarded and the event `late_result_discarded` is written.
- `max_parallel` running steps per task, plus the existing per-user cap.
- Retry follows the per-step policy, with exponential backoff capped at
  `max_backoff_seconds` and `ORCH_RETRY_MAX_BACKOFF_SECONDS`, using `next_attempt_at`. The
  existing `should_retry` / `classify_error` rules decide eligibility.
- A non-idempotent step whose outcome is unknown becomes `uncertain`. It blocks its
  dependents until it is reconciled through the ledger or an operator.
- A step failure does not restart the workflow:
  - `fail_run` cancels pending steps and propagates cancellation to running ones;
  - `continue` lets independent branches finish.
  Retry of a failed run re-queues only the failed and uncertain steps and their skipped
  dependents. Succeeded steps keep their outputs.
- Cancellation:
  - the task gets `cancel_requested`;
  - pending steps are cancelled at once;
  - running steps are cancelled through `Hooks.cancelled`, which kills the sandbox container
    or abandons in-process work;
  - late results are discarded.
- Pause stops new claims; running steps finish. Resume allows claims again.

## 7. Trace events (additions to `orch.task_events.event`)

- Step lifecycle: `step_ready`, `step_skipped`, `step_claimed`, `lease_renewed`,
  `lease_expired`, `late_result_discarded`, `step_uncertain`, `step_reconciled`,
  `checkpoint_saved`.
- Control: `cancel_propagated`, `run_paused`, `run_resumed`, `run_retry_requested`.
- Budget and policy: `budget_exhausted`, `policy_violation`, `sandbox_started`,
  `sandbox_finished`, `isolation_refused`, `side_effect_recorded`.
- Plugin lifecycle: `plugin_validation_finished`, `plugin_approval_requested`,
  `plugin_approved`, `plugin_revoked`.

Every event carries `correlation_id`, `step_id`, `plugin_id`/`plugin_version` and
`execution_id` where they apply, and `detail` with bounded, redacted, id-only content (no
input values, no secrets, no host paths). `detail.fence` is set on lease events.

## 8. Runtime API (for Astra; owned by workstream F, consumed by workstream G)

All under `/api/v1/runtime`, authenticated with the existing cookie + CSRF. Owner-scoped
(an admin sees all). Mutations take an `Idempotency-Key` header.

| Method | Path | Body / query | Response |
|---|---|---|---|
| GET | `/runs` | `workflow_id?`, `status?`, `limit` ≤ 100, `offset` | `Page[RuntimeRunSummary]` |
| GET | `/runs/{run_id}` | — | `RuntimeRunDetail` (run + steps + edges) |
| GET | `/runs/{run_id}/events` | `after_id?`, `limit` ≤ 500 | `{items: TraceEvent[], last_id}` (incremental live status by polling) |
| POST | `/runs/{run_id}/pause` · `/resume` · `/cancel` | `{reason?}` | `RuntimeRunDetail` |
| POST | `/runs/{run_id}/retry` | `{step_keys?: string[]}` | `RuntimeRunDetail` |
| POST | `/runs/{run_id}/steps/{step_id}/reconcile` | `{decision: "done" \| "not_done", note?}` (admin) | `RuntimeRunDetail` |
| GET | `/workflows/{workflow_id}/versions/{version}/graph` | — | `{nodes, edges, levels, plan_sha256}` |

`RuntimeRunSummary`:
- `id`, `workflow_id`, `workflow_version`, `title`, `status`, `paused`, `cancel_requested`;
- `engine`, `python_only`;
- `created_at`, `finished_at`;
- `step_counts` (by status);
- `ai_calls`, `ai_tokens`.

`RuntimeRunDetail` = the summary plus:
- `budget`, `budget_used`;
- `steps[]` and `edges[]` (`{from, to}` by step key);
- `correlation_id`.

Each step in `steps[]` carries:
- identity: `id`, `key`, `name`, `status`, `skip_reason`, `parent_key`, `iteration_index`;
- graph: `depends_on`, `trigger_rule`, `condition` (the AST, display only);
- plugin: `plugin_id`, `plugin_version`;
- execution: `isolation`, `python_only`, `attempt`, `max_attempts`, `error_code`,
  `execution_id`, `approval_request_id`, `artifact_refs`;
- timing: `ready_at`, `started_at`, `finished_at`;
- resources: `queue_ms`, `duration_ms`, `cpu_ms`, `peak_memory_bytes`, `resource_source`;
- `checkpoint_seq`.

Unmeasured numbers are `null`. Approvals use the existing approvals API
(`/api/v1/approvals…`), linked by `approval_request_id`.

Plugin lifecycle (owned by workstream D+E, under `/api/v1/plugins`, admin):
- `POST /{plugin_id}/versions/{version}/validate`;
- `POST /{plugin_id}/versions/{version}/request-approval`;
- `POST /{plugin_id}/versions/{version}/activate`;
- `POST /{plugin_id}/versions/{version}/disable`;
- `POST /{plugin_id}/versions/{version}/revoke` (body `{reason}`);
- `POST /imports` (a sandbox bundle: manifest + files, admin only; creates a `draft` version
  with an artifact).

## 9. Ownership boundaries

| Workstream | Owns (may edit) | Must not edit |
|---|---|---|
| Lead | migration 0045, `app/models/{orch,plugins}.py`, `app/core/config.py` Phase 3 block, `contract.py` enums/request fields, `app/runtime/policy.py` interface, `app/sandbox/protocol.py`, `app/ai/python_only.py`, this document, final docs | — |
| A Sandbox | `app/sandbox/**` (except protocol.py: compatible additions only), `sandbox/` (image, seccomp), `app/workers/sandbox_launcher.py`, compose `sandbox-launcher` service, the sandbox branch of `app/plugins/executor.py` + the population of execution isolation/resource columns, revision 0046, `tests/test_sandbox_*` | engine, registry, API |
| B+C Engine | `app/workflows/**`, `app/orchestrator/graph_store.py`, `app/orchestrator/side_effects.py`, `app/orchestrator/task_runner.py`, `app/workers/orchestrator.py`, the graph hooks in `task_store.py`, `app/plugins/workflows.py`, `app/plugins/demos.py`, revision 0048, `tests/test_graph_*`, `tests/test_workflow_*`, `tests/test_recovery_*` | executor internals, registry |
| D+E Policy/Lifecycle | `app/runtime/policy.py` implementation, `app/plugins/registry.py`, `app/plugins/validation.py`, `app/plugins/closure.py`, `app/plugins/catalogue.py` (+ lock file), regex engine changes in `app/plugins/library/**`, the python-only hooks in `app/ai/{gateway,providers/base}.py` and `app/integrations/claude_cli.py`, Freefall stop class (`app/plugins/adapters/orch_actions.py`), the lifecycle/import endpoints in `app/api/v1/plugins.py`, revision 0047, `tests/test_policy_*`, `tests/test_lifecycle_*` | executor, engine |
| F Observability/API | `app/api/v1/runtime.py`, `app/schemas/runtime.py`, `app/api/v1/observatory.py` additions, the retention job (existing scheduler), `app/plugins/metrics.py`, revision 0049, `tests/test_runtime_api_*`, `tests/test_retention_*` | engine internals |
| G Astra | `astra-phase3`: `src/features/runtime/**`, `src/services/runtime.ts`, router and nav entry, tests | other features |
| T Review | read-only review, plus new tests under `tests/test_security_review_*` | production code (findings go back to the owner) |

A change needed outside your area: write it down in your handover note under "requests to
other workstreams". Do not make the change.

## 10. Working rules for every workstream

- Branch `p3/<ws>` in your own worktree `/home/svskhd8/work/p3-<ws>`, created from
  `feat/phase3-runtime`. Commit with
  `git -c user.name=Claude -c user.email=noreply@anthropic.com commit …`. Do not push. Do not
  `git stash`.
- Python: `/home/svskhd8/work/venv-phase1-stab/bin/python` with `PYTHONPATH=<your worktree>`.
  Install extra packages only into a venv of your own copied from it. Changes to
  `pyproject.toml` dependencies go to the lead in your handover.
- Tests:
  - one throwaway Postgres 17 container per workstream, named `p3-<ws>-pg`, started with
    `--cpus 1 --memory 768m` on port 555xx (A 55521, B 55522, D 55523, F 55524, T 55525);
  - `TEST_DATABASE_URL` points at it;
  - run only your targeted tests, under `nice -n 15`. The full suites are the lead's job;
  - the production server is shared: never more than one sandbox container per workstream
    at a time, and never touch containers you did not create;
  - remove your test containers when you finish.
- The latest `ruff` (CI uses the newest release; it also formats Python blocks in markdown)
  must pass on your changes: `ruff check` and `ruff format --check`.
- Finish with a handover note `docs/platform/phase3-notes/<ws>.md` covering:
  - what you built;
  - tests and their results;
  - known limitations;
  - requests to other workstreams.
