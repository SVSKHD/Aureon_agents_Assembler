# 04 — Workflow engine specification (extension of `orch.*`)

Baseline is VERIFIED (`app/models/orch.py:39-124`, `app/orchestrator/tasks.py`, `task_store.py`, `task_runner.py`,
`app/workers/orchestrator.py:49-92`, design history `docs/45-task-engine-design.md` §12). Everything below the
baseline table is PROPOSED.

## 1. Baseline
| Aspect | Today |
|---|---|
| States | task: queued, running, awaiting_approval, succeeded, failed, cancelled; step: pending, awaiting_approval, running, succeeded, failed, skipped, cancelled (`tasks.py:17-33`) |
| Ordering | strictly sequential by `ordinal`; `_current_step` = lowest pending (`task_store.py:453`) |
| Claim | conditional UPDATE queued→running, per-user concurrency cap via `core.users FOR UPDATE` (`task_store.py:544-618`) |
| Lease | whole task, `ORCH_TASK_LEASE_SECONDS`=120, **no renewal** → step timeout ≤ 105 s (`task_store.py:46,202`) |
| Recovery | `recover_expired` (`task_store.py:759-821`) treats expired leases as timeouts → retry rules |
| Retry | idempotent: retry on unreachable/not_configured/timeout/upstream_error; non-idempotent timeout → `outcome_unknown` (`tasks.py:81-110`); backoff base·2^(n-1) capped |
| Idempotency | `Idempotency-Key` + sha256 body digest; mismatch → 409 (`task_store.py:169-310`); step key `orch-{step_id}` |
| Approval | `ApprovalGate.request(kind="orch.step")`, artifact recomputed (drift invalidates) (`task_store.py:463-541,835-897`) |
| Events | `orch.task_events`, single writer `_event()` (`task_store.py:123`); append-only by convention, no hash chain |
| Dispatch | `freefall` only (`task_runner.py:161`) |
| Deployment | **no compose service** → not running (VERIFIED: `compose.yaml` services list; Phase 1 adds a disabled profile) |

## 2. New concepts
| Concept | Storage |
|---|---|
| Workflow | `orch.workflows(id, slug, owner, created_at, archived)` |
| Workflow version | `orch.workflow_versions(id, workflow_id, version, definition jsonb, plan jsonb, sha256, status draft/approved/retired, approved_by, created_at)` |
| Run | existing `orch.tasks` + `workflow_version_id`, `trace_id`, `trigger_kind` (manual/cron/event/chat/voice), `inputs jsonb`, `budget jsonb`, `parent_task_id` |
| Step | existing `orch.task_steps` + `step_key`, `plugin_id`, `plugin_version`, `depends_on text[]`, `condition`, `optional`, `checkpoint jsonb`, `lease_owner`, `locked_until`, `span_id`, `ai_purpose` |

Legacy tasks (no workflow version) keep working: all new columns nullable; `_current_step` stays for them.

## 3. Execution model
* **Ready set**: a step is ready when all `depends_on` are `succeeded`/`skipped` and its `condition` is true.
  Condition false → `skipped` with event `step_skipped{reason:"condition"}`.
* **Step-level leases** (new columns on `task_steps`): the worker claims ready steps with `FOR UPDATE SKIP LOCKED`;
  the task row lease becomes a coordination lease only. Parallel fan-out = several ready steps claimed concurrently,
  bounded by `max_parallel` per task and the existing per-user cap.
* **Lease renewal** (heartbeat) every `lease/3` while a handler runs → removes the 105 s cap. Loss of renewal ⇒
  handler is cancelled locally (cooperative) and the step goes through the existing timeout/`outcome_unknown` rules.
* **Checkpoints**: long handlers may call `ctx.checkpoint(state)`; persisted on the step; on retry the handler
  receives the last checkpoint. Outputs > 8 KB (cap `task_store.py:42`) go to the artifact store with a reference.
* **Conditions/loops**: safe expression evaluator; `foreach` expands into child steps at runtime up to `max_items`.
* **Failure policy** per step: `retry{max, backoff}`, `on_failure: fail_run | continue | skip_dependents`,
  `optional` (AI steps default optional when declared so).
* **Partial re-run**: new run of the same version with `resume_from=<task_id>` copies succeeded step outputs whose
  input hash is unchanged (`input_digest` per step).
* **Triggers**: manual (API/Astra), cron (scheduler task `orch.enqueue_workflow` — scheduler becomes a trigger),
  event (internal bus), chat/voice (Phase 6).
* **Human approval checkpoints**: `approval: required` on any step or forced by plugin kind `write`, reusing
  `orch.step` approvals; approval artifact = step key + plugin version + resolved inputs hash.

## 4. Safe restart behaviour
1. Worker start: `recover_expired` for tasks **and** steps; expired step leases → retry rules.
2. SIGTERM: stop claiming, let running handlers checkpoint for `grace_s`, release leases with event `lease_released`.
3. Non-idempotent `write` steps never retry blindly: `outcome_unknown` → human review in Approval Center.
4. All domain queues that predate the engine (backtests, image jobs, code tasks) get the same lease/recover pattern
   (backtests done in Phase 1 branch, see 01 §5).

## 5. Budgets & AI in steps
Run budget (`max_ai_usd`, `max_ai_calls`) is reserved via the gateway budget layer (`app/ai/budget.py`) with a
run-scoped key; an `ai` step exceeding it fails `budget_exhausted` (or is skipped if `optional`).

## 6. Events (additions)
`step_ready, step_skipped, step_checkpoint, lease_renewed, lease_released, ai_call_started, ai_call_finished,
plugin_resolved, budget_reserved, budget_exhausted, run_resumed`. Events gain `trace_id, span_id, seq`; an optional
per-task hash chain (`prev_hash`, `hash`) mirrors `audit.approval_events` for tamper evidence.

## 7. Invariants (tested)
* A step runs at most once concurrently (lease uniqueness). * Det workflow ⇒ zero `ai.usage` rows with its trace id.
* Same version + same inputs ⇒ same plan hash. * Revoked plugin ⇒ new runs refuse, in-flight runs finish or fail per policy.
* Every displayed status in Astra = latest event for that task/step (no client inference).
