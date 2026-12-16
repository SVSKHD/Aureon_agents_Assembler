# 45. Persistent task engine: design (Phase 4)

Status: **v1 implemented** on the owner's recommended defaults (section 9). Section 12 lists what
was built and where it differs from this design. Nothing here is deployed to production.

## 1. Goal

Let a user (or an admin acting for a user) ask Aureon to do work that outlives the browser
session: run now, run later, repeat, run several steps in parallel or in sequence, retry,
cancel, wait for approval, and show history. Work continues when the browser closes. Each
step runs on a registered agent (see docs/42) through its existing adapter.

## 2. What exists today, and why it is not enough

| Piece | Today | Gap for Phase 4 |
|---|---|---|
| `agents.scheduled_jobs` | One cron string per job, code-registered `task` name, retry with backoff, lease (`locked_until`) | No one-off or "now" jobs, no owner, no multi-step graph, no cancel, no inputs. Jobs are system jobs, not user jobs. |
| `agents.agent_runs` | One row per execution; `status` already allows `cancelled`; `details` JSONB (ids only) | No link to a multi-step task, no input reference, no per-step ordering |
| `agents.code_tasks`, trading, market-data queues | Domain-specific queues | Each has its own lifecycle; nothing general to reuse |
| `audit.approval_requests` (`ApprovalGate`) | Persisted approval with policy, expiry, self-approval rule, hash-chained events | Reusable as the approval gate. It is not a scheduler and does not run work. |
| Freefall `tasks` | Freefall owns its own task lifecycle and `Idempotency-Key` on submit | Aureon must not duplicate Freefall's device-side safety. It only records and relays. |

Conclusion: extend the patterns (lease, backoff, `agent_runs` for execution history, the
approval gate), but keep the user-facing task model separate from `scheduled_jobs`. Mixing
them would give system cron jobs owners, graphs and cancellation they do not need, and would
risk changing a stable scheduler.

## 3. Recommended model: a general task table with steps

Two new tables in a new schema `orch`:

- **`orch.tasks`**: one row per user-visible task.
  - `id` (UUID), `owner_user_id` (FK users; required), `created_by` (user or `svc:` actor),
    `title`, `status`, `trigger` (`now` | `at` | `cron`), `run_at`, `cron`, `timezone`,
    `next_run_at`, `lease_owner`, `locked_until`, `cancel_requested_at`, `created_at`,
    `updated_at`, `finished_at`, `idempotency_key` (unique per owner).
  - `status`: `draft` | `awaiting_approval` | `scheduled` | `queued` | `running` |
    `succeeded` | `failed` | `cancelled` | `paused`.
- **`orch.task_steps`**: the graph.
  - `id`, `task_id`, `ordinal`, `name`, `agent_id` (registry id), `action` (must be in that
    manifest's `actions`), `input` (JSONB, validated against the action schema),
    `depends_on` (array of step ids), `status`, `attempt`, `max_attempts`, `timeout_seconds`,
    `retry_backoff_seconds`, `approval_request_id` (nullable), `external_ref` (e.g. a Freefall
    task id), `output_summary`, `error_code`, `started_at`, `finished_at`.
  - Parallel steps are steps with the same dependencies. Sequential steps depend on the
    previous step. No cycles: a step may depend only on lower ordinals (checked on write).
- **`orch.task_events`**: append-only history (`task_id`, `step_id`, `event`, `actor`, `at`,
  `detail` with ids and codes, never instruction text). Same rule as audit: the instruction
  text is never stored in the event log; only a digest.

`agents.agent_runs` remains the per-execution record. Each step attempt writes one run with
`task` set to `orch:<action>` and `details` holding `task_id` and `step_id`. This keeps one
execution history view, and the existing run APIs work.

## 4. Execution

- A worker process (new module `app/workers/orchestrator.py`, run like the scheduler) polls
  for due work: `orch.tasks` with `status in (scheduled, queued)` and `next_run_at <= now()`
  (or `now`). It claims rows with `SELECT ... FOR UPDATE SKIP LOCKED` and sets `lease_owner`
  and `locked_until`, so a crashed worker's work becomes claimable again after the lease
  expires. This is the same lease idea as `scheduled_jobs`.
- Steps run when all dependencies are `succeeded`. Ready steps of one task may run in
  parallel, bounded by a per-task and global concurrency cap (settings, not hardcoded).
- A failed step retries with exponential backoff, capped, up to `max_attempts`. Then the step
  is `failed`. Its dependants become `skipped`. The task becomes `failed` unless the step is
  marked `continue_on_failure`.
- **Cancellation** sets `cancel_requested_at`. Queued steps become `cancelled` at once. A
  running step is asked to stop through its adapter; if the adapter has no cancel, the step
  finishes and the result is recorded as `cancel_requested`. Freefall steps call
  `POST /tasks/{id}/cancel`.
- **Recovery** on startup: any row with an expired lease and status `running` is set back to
  `queued`. A step that was mid-call is retried only if its action is idempotent (see 5).
- **Recurrence**: a cron task re-arms `next_run_at` after each run, if the task is still
  enabled. A pause stops new runs. Missed runs during downtime run once (coalesced), not once
  per missed slot.

## 5. Idempotency and retries

- Every step has a stable idempotency key: `sha256(task_id + step_id + attempt_group)`. It is
  sent to the agent when the adapter supports it. Freefall task submit already requires
  `Idempotency-Key`, so retries of a submit cannot create two tasks.
- A step's manifest marks each action `idempotent: true|false`. Non-idempotent actions are
  never automatically retried after a timeout whose outcome is unknown. They go to `failed`
  with `error_code = outcome_unknown` and need a human decision. This is the safe default.
- Retry count and backoff are per step, with platform defaults set in config.

## 6. Approvals

- A step can require approval. Its `approval_request_id` points to an `audit.approval_requests`
  row, filed through the existing `ApprovalGate`, with the step's action kind. The task moves
  to `awaiting_approval`; the step waits.
- Approval does not bypass the agent's own safety. Freefall still enforces its local device
  lock. Approval only permits Aureon to send the step.
- A rejected or expired approval fails the step with `approval_denied` or `approval_expired`.
- Trading actions that would place live orders are refused by the existing approval engine
  (docs/23, docs/29) and are not routed through this engine in v1.

## 7. Ownership and isolation

- Every task has `owner_user_id`. Users see and cancel only their own tasks. Admins see all,
  as in the existing admin scopes (docs/41).
- A step may run only if the owner holds the scopes its action requires. The token issued for
  the step is minted at run time for the owner (or the svc actor), with `act` delegation as in
  docs/43. A token is never stored on the task.
- A task cannot grant itself more scope than its owner has at run time. A revoked user's
  queued tasks are cancelled at the next claim (the subject cutoff in docs/41 applies).

## 8. API (v1, for review)

- `POST /v1/orchestrator/tasks` (CSRF; `Idempotency-Key` required): create with steps and a
  trigger. Returns 202 with the task id.
- `GET /v1/orchestrator/tasks`, `GET /v1/orchestrator/tasks/{id}` (steps, status, events).
- `POST /v1/orchestrator/tasks/{id}/cancel`, `POST /v1/orchestrator/tasks/{id}/pause`,
  `POST /v1/orchestrator/tasks/{id}/resume`.
- `POST /v1/orchestrator/tasks/{id}/steps/{step_id}/approve` and `/reject` are not separate
  endpoints; the approval engine's own endpoints are used.

All routes need auth and CSRF on writes. They go into the route-auth and UI-manifest tests
(`tests/test_route_auth.py`, `tests/test_ui_manifest.py`), like the existing orchestrator
routes.

## 9. Owner decisions needed before the schema

1. **General table or extend `scheduled_jobs`?** This doc recommends a new `orch` schema, and
   leaving `scheduled_jobs` for system jobs. Extending it is possible, but it would give system
   cron rows user owners and graphs.
2. **Recurrence in v1?** Recommended: one-off (`now`/`at`) and single-step or sequential
   tasks in v1; parallel fan-out and cron recurrence in v2. Recurrence touches
   coalescing and time zones, which need their own tests.
3. **Idempotency default.** Recommended: non-idempotent actions are never auto-retried after
   an unknown outcome (section 5). Confirm, or name the actions you want retried
   automatically.
4. **Approval scope.** Recommended: approval gates per step, using the existing approval
   engine, and no live trading through this engine in v1. Confirm.
5. **Per-user concurrency and quota caps.** Values come from settings, not hardcoded.
   Confirm the owner will set them.

## 10. Implementation plan once decided

1. Migration `orch.tasks`, `orch.task_steps`, `orch.task_events`, with checks and indexes on
   `(status, next_run_at)` and `(owner_user_id, created_at)`.
2. Pure state machine module `app/orchestrator/tasks.py` (transitions, DAG validation,
   retry math, skip propagation). Unit-tested without a DB.
3. Store and worker: claim/lease/recovery, using `SKIP LOCKED`. Tested against the local
   Postgres 16 (`scripts/test_db.sh` with `PG_ADMIN_URL`), since this code is DB-bound. Its
   tests must not be skipped in the final run.
4. Action dispatch through the registry adapters, with the Freefall mock as the first real
   target. Cancel and recovery tests.
5. API routes and route-auth/UI-manifest entries.
6. Docs update and progress file.

Test targets: state-machine transitions (unit); concurrency via two workers racing for one
task (DB); crash mid-step recovery (DB); approval deny and expiry (DB); owner isolation (API);
replayed create with the same `Idempotency-Key` returns the same task (API).

## 11. Not in this design

- Cross-agent streaming of step output (step output is a summary and an external reference).
- Human-in-the-loop editing of a running task's graph.
- Distributed locking beyond Postgres leases.

## 12. Implemented in v1: what was built, and where it differs

Owner decisions (section 9) were taken on the recommended defaults:

1. New `orch` schema (migration 0036): `orch.tasks`, `orch.task_steps`, `orch.task_events`.
   `agents.scheduled_jobs` is unchanged.
2. v1 runs one step after another. Parallel fan-out and cron recurrence are not built. A task
   is `now` or `at`.
3. A non-idempotent step whose outcome is unknown is never retried. The catalogue (below) has
   only idempotent actions today, so this rule is covered by store tests, not by a live action.
4. Each step with approval gets a request in `audit.approval_requests` (kind `orch.step`).
   Approval quorum, re-auth and expiry are the existing engine's. A denied, expired or
   invalidated approval fails the step with `approval_<status>`. Live trading is excluded.
5. Limits are settings, not constants: `ORCH_TASK_LEASE_SECONDS` (120),
   `ORCH_TASK_POLL_SECONDS` (2), `ORCH_TASK_WORKER_CONCURRENCY` (4),
   `ORCH_TASK_MAX_RUNNING_PER_USER` (2), `ORCH_TASK_MAX_STEPS` (10),
   `ORCH_TASK_RETRY_CAP_SECONDS` (3600). These are operational defaults, to be tuned.

Deviations from sections 3-4, and why:

- **No `agent_runs` rows.** `agents.agent_runs.agent_id` references `agents.agents`, which holds
  the internal agents only. Freefall is not there, so a run row would break the foreign key.
  Step history is in `orch.task_events` instead.
- **No `depends_on` column.** Steps are ordered by `ordinal`. A DAG column would be unused in
  v1 and would need validation that is not yet written.
- **Step input is stored.** A Freefall step needs its instruction to run, so `task_steps.input`
  holds it. Only the owner and admins can read it through the API. Events and audit never
  contain it. The approval artifact is the same input, and a change to it invalidates the
  approval.
- **One step per claim.** A worker leases a task only while it runs one step. A step's timeout
  must end before the lease does (`timeout <= lease - 15 s`), so a lease is never taken while
  the step is still running. A worker that loses its lease writes nothing (`lease_lost`).
- **Per-owner cap is exact.** Claims lock the owner row, so two workers cannot both see room
  under `ORCH_TASK_MAX_RUNNING_PER_USER`.

Catalogue (`app/orchestrator/actions.py`), closed:

| Action | Approval | Idempotent | Scope needed |
|---|---|---|---|
| `freefall.capabilities` | no | yes | `freefall:read` |
| `freefall.task.submit` | yes | yes (Freefall keys submit by `Idempotency-Key = orch-<step id>`) | `freefall:tasks:manage` |
| `freefall.task.cancel` | no | yes | `freefall:tasks:manage` |

**Limit of v1:** every action is Freefall, and a user's token has only `agents:read`. So today
only an admin can create a task. Actions for ordinary users are a follow-up that needs their own
scope and review.

API (`/api/v1/orchestrator/tasks`): `POST` (CSRF, `Idempotency-Key`; 201 new, 200 replay, 409
conflicting key), `GET` (own; admins may pass `all=true`), `GET /{id}` (steps and events),
`POST /{id}/cancel`, `/pause`, `/resume` (CSRF). Other people's tasks answer 404.

Worker: `python -m app.workers.orchestrator`. Each pass recovers expired leases, claims due
tasks, runs their steps with per-step timeouts, and writes results. The worker registers the
`orch.step` approval kind at start, and so does the API at startup.

Tests: `tests/test_orchestrator_tasks.py` (rules, catalogue, runner; no DB),
`tests/test_orchestrator_tasks_db.py` (store and worker, against Postgres), and
`tests/test_orchestrator_tasks_api_db.py` (routes).

Not built, and still open: cron recurrence, parallel steps, cross-agent streaming, user-scope
actions, and an operations checklist for running the worker in production.
