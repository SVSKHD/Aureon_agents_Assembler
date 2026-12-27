# Phase 5, Workstream D: Agent Observatory

The Observatory is one place to see and steer agent workflows. It **reuses** the systems that
already own each fact and adds no second runtime, approval engine or AI accounting.

| Need | Source of truth (reused) | Observatory surface |
|---|---|---|
| Live execution tracing | `orch.task_events` through `GET /api/v1/runtime/runs/{id}/events?after_id=` (incremental) | Astra polls it (2 s, backing off to 15 s; stops when the run ends) |
| Python vs AI per operation | `plugins.executions`, `ai.usage` (an execution is AI-assisted iff an `ai.usage` row references it), `plugin_versions.ai_usage` | `GET /observatory/runs/{id}/operations` |
| Why AI was (not) used | `ai.usage.purpose` / `necessity` (declared at each call), `orch.tasks.python_only`, the AI switch | the `explanation` of each operation |
| Model, tokens, cost | `ai.usage` (model requested, `response_model`, tokens, cost; `tokens_known` / `cost_known`) | per call and per step; unknown is `null`, never 0 |
| Plugin reuse | `metrics.summary()` (runs and workflows per plugin, success rate) | `GET /observatory/analytics` (Phase 2) |
| AI dependency reduction | `replaces_ai_purpose`, `necessity`, runs that never used AI | `GET /observatory/recommendations` (rules + evidence counts) |
| Pause / resume / cancel / retry | `POST /api/v1/runtime/runs/{id}/{action}` (`orch.control_requests`, idempotency keys, audit) | buttons call these routes unchanged |
| Approvals | `audit.approval_requests` and `/api/v1/approvals` (reauth, policies) | `GET /observatory/attention` links `approval_request_id`; the decision is made in the approvals inbox |
| Per-workflow AI on/off | **new** `orch.workflow_ai_policies` (migration 0057) | `GET`/`PUT /observatory/workflows/{id}/ai-policy` |
| Resources | `plugins.executions` cpu_ms, peak memory, queue_ms, isolation (`metrics.runtime_stats`) | analytics `runtime`; storage in Workstream E |
| Failures and history | `plugins.executions` errors, `orch.tasks` | `GET /observatory/failures` (grouped, sample runs); `/runs` paging |

## New endpoints (all owner-scoped; an admin sees every owner)

- `GET /api/v1/observatory/runs/{run_id}/operations`: the run's steps.
  - Each step is classified `python | ai | not_run | unknown` with a plain explanation, its
    executions and its AI calls.
  - Run flags: `python_only`, `ai_switched_off`, `paused`.
- `GET /api/v1/observatory/attention`: runs that need a person. These are:
  - runs awaiting approval (with the approval id),
  - paused runs,
  - runs that failed in the last 24 h.
- `GET /api/v1/observatory/failures?since&until&workflow_id`: failed, timed-out and refused
  executions grouped by workflow, plugin and error, with up to 5 sample runs each.
- `GET /api/v1/observatory/recommendations?since&until&workflow_id`: three rules, each with
  `ai_calls`, `cost_known_usd`, `cost_unknown_calls` (and `runs`):
  - `plugin_replaces_purpose`: AI calls for a purpose that an approved or active plugin
    declares it replaces.
  - `replaceable_calls`: calls declared `replaceable` or `optional`.
  - `unused_ai_allowance`: succeeded graph runs that were allowed AI but made no AI call.
    Workflows whose AI is already switched off are left out.
- `GET /api/v1/observatory/workflows/{id}/ai-policy`: returns
  - the switch,
  - whether the latest version is Python-only,
  - `effective_new_runs` (`python_only | ai_allowed | unknown`).
- `PUT /api/v1/observatory/workflows/{id}/ai-policy {ai_enabled, reason}`:
  - Admin only, CSRF-protected, and writes the audit event `workflow_ai_policy_set`.

## The AI switch only tightens

- **Off.** `graph_store.create_graph_task` creates the run with `python_only = true`. The
  existing enforcement then applies:
  - the step policy refuses plugins whose `ai_usage` is not `none`;
  - `python_only_scope` blocks every model entry point (gateway, providers, Claude CLI,
    transcription);
  - a step that reaches one fails with `python_only_model_call`.
- **On.** The version's own setting applies again. A Python-only version stays Python-only,
  so the switch cannot widen what a version allows.
- **Runs already created keep their setting.** To stop them, pause or cancel them in Runtime.
- **The app cannot DELETE switch rows**, since that would silently turn AI back on.
  `roles.sql` section 4d keeps it that way.
- Downgrade of 0057 drops the table only while it is empty (`keep_data`).
- The created run event records `ai_switched_off`, so the explanation states why a run was
  Python-only.

## Not done here (deliberately)

- **No SSE for run events.** The incremental events route plus polling is already the
  runtime's live view, and it keeps load predictable.
- **Graph steps never request approvals today** (`approval_required = false` in
  `graph_store`). The Observatory shows approval waits of sequential tasks and links to the
  inbox. It does not invent a new approval path.
- **Storage metrics for artifacts** arrive with Workstream E (`ARTIFACT_STORE_ROOT`).

## Tests

`tests/test_observatory_insights_db.py` checks:

- AI switch off makes the probe step fail with `python_only_model_call`. Runs created before
  the switch are unaffected, and switching back on restores AI. Non-admins get 403, and the
  switch writes an audit row.
- An AI step is explained from its declared purpose and necessity. Unknown cost and tokens
  stay `null`.
- Owner scoping on every route.
- Recommendations with their evidence counts. The unused-allowance rule disappears once AI
  is switched off.
- Attention for failed and paused runs, and failure groups with sample runs.
- The 0057 downgrade refuses while the table has data and works when it is empty.

No real AI calls are made: usage rows are inserted as the gateway's accounting would write them.
