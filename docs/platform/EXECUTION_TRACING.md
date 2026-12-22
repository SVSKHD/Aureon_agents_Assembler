# Execution tracing (Phase 2)

Source of truth: migration `alembic/versions/20261223_0042_orch_trace_workflows.py`,
`app/orchestrator/task_store.py` (`_event`, the single orch event writer),
`app/orchestrator/task_runner.py` (plugin bridge), `app/plugins/context.py` (`TraceContext`),
`app/plugins/redact.py`, `app/api/v1/observatory.py`. Tracing extends the existing orch engine;
there is no separate span store (the `obs.spans` table of [08](08-database-and-api.md) was not
built).

Short refs: `executor.py`, `redact.py`, `metrics.py`, `context.py` are under `app/plugins/`; `budget.py` is `app/ai/budget.py`; `task_store.py`, `task_runner.py` under `app/orchestrator/`; `observatory.py` is `app/api/v1/observatory.py`; `0041:`/`0042:` = the migration files. Line numbers verified at a205c51.

## 1. The chain and the columns that link it

| Hop | Record | Link to the next hop |
|---|---|---|
| User request | `POST /api/v1/workflows/{id}/versions/{v}/runs` with `Idempotency-Key` (`app/api/v1/workflows.py:194-267`) | creates `orch.tasks` with `owner_user_id`, `idempotency_key` (unique per owner); audit `workflow_run_started {task_id, workflow}` (:249-253) |
| Workflow version | `orch.workflow_versions (workflow_id, version)` unique, immutable (0042:97-119) | `orch.tasks.workflow_id`, `workflow_version` (0042:49-50; **no FK**) |
| Run | `orch.tasks.id`, `correlation_id` (trace root, set on every new task: task_store.py:475) | `orch.task_steps.task_id` |
| Step | `orch.task_steps.id`; `plugin_id`, `plugin_version` = exact pin (0042:57-58) | `plugins.executions.step_id` (no FK), `run_id` (FK SET NULL) |
| Plugin version | `plugins.plugin_versions (plugin_id, version)` | `plugins.executions (plugin_id, plugin_version)` FK RESTRICT (0041:242-247) |
| Execution | `plugins.executions.id` (= request `execution_id`), `correlation_id`, `attempt`, `idempotency_key` | `ai.usage.execution_id`; `orch.task_events.execution_id` |
| AI call | `ai.usage` row with `correlation_id`, `workflow_id`, `workflow_version`, `run_id`, `step_id`, `execution_id`, `retry_count` from the bound `TraceContext` (budget.py:160-182) | none (no FK; indexed, 0043:74-77) |
| Approval | orch action steps only: `orch.task_steps.approval_request_id` → `audit.approval_requests`, target `task:<id>:step:<ordinal>` (task_store.py:685-710). Plugins that require approval are refused in Phase 2 ([PLUGIN_REGISTRY.md](PLUGIN_REGISTRY.md) §5) | events `approval_requested/granted/denied/expired/invalidated` (task_store.py:702, :1099-1114) |
| Artifact | `plugins.executions.artifact_refs[] = "artifact:<ai.artifacts.id>"`; `ai.artifact_versions.note = "plugin <ref> execution <id>"` (executor.py:328, :677) | owned by the run's user |
| Result | `orch.task_steps.output` = bounded summary `{execution_id, status, output_digest, artifact_refs, python_only, replayed, summary}` (task_runner.py:127-144); full (redacted, bounded) output in `plugins.executions.output` | |

`GET /api/v1/observatory/traces/{correlation_id}` returns the whole chain for one correlation id.

## 2. Orch columns added in 0042

| Table | Column | Meaning |
|---|---|---|
| `orch.tasks` | `workflow_id`, `workflow_version`, `correlation_id` | NULL for ad-hoc tasks created before 0042; indexes `ix_orch_tasks_correlation`, `ix_orch_tasks_workflow` (:49-55) |
| `orch.task_steps` | `plugin_id`, `plugin_version` | the exact pinned version of a plugin step (:57-58) |
| `orch.task_events` | `event_uuid` | NOT NULL, default `gen_random_uuid()`, UNIQUE `uq_orch_task_events_event_uuid` (:60-69) |
| | `parent_event_uuid` | previous event of the same step, else of the task (task_store.py:252-263) |
| | `correlation_id` | defaults to the task's (task_store.py:249-251) |
| | `execution_id`, `plugin_id`, `plugin_version`, `status` (≤24), `duration_ms` | set on plugin and step events (:70-79) |
| | indexes | `(correlation_id, id)`, `(execution_id)` (:80-83) |

All additive and nullable, so the previous image keeps writing events (0042:11-12).

## 3. Event sequence for one plugin step

| # | `event` | `status` | Trace fields | Written in | Line |
|---|---|---|---|---|---|
| 1 | `created` (task) | `queued` | correlation | `create_task` transaction | task_store.py:504 |
| 2 | `step_started` | `running` | plugin id/version; detail `{step, attempt}` | `claim_due` transaction (worker pass) | task_store.py:716-726 |
| 3 | `plugin_execution_started` | `running` | execution_id, plugin; detail `{step, attempt, execution_id[, warning]}` | the executor transaction that commits the `running` row (executor.py:543-545) | task_runner.py:246-272 |
| 4 | `plugin_execution_finished` | execution status | execution_id, plugin, `duration_ms`; detail `{error_class, error_code, retry_count, output_digest, artifact_refs, ai_calls, python_only}` | the executor's finish transaction (executor.py:723-725) | task_runner.py:274-290 |
| 5 | `step_succeeded` / `step_retry` / `step_failed` | `succeeded` / `retry` / `failed` | execution_id, plugin, duration | `finish_step` transaction | task_store.py:883-891, :940-948, :952-960 |
| 6 | `succeeded` / `failed` / `cancelled` (task) | — | — | same transaction as 5 when the task ends | task_store.py:585 |

A pre-run refusal writes 4 without 3 (executor.py:538-542). A replay, or a refusal with no
execution row, still gets a `plugin_execution_finished` event written by the bridge
(task_runner.py:326-355); a late finish after recovery does not write a second one
(`_finished_event_exists`, :214-229). Recovery writes `lease_expired` and, for a closed running
execution, `plugin_execution_finished` with actor `recovery` (task_store.py:1019-1062).

## 4. Durability

Events are written with `db.add` + `flush` in the **same session and transaction** as the state
change they describe (`_event`, task_store.py:264-281): the `running` row and event 3 commit
together, the finished row and event 4 commit together, the step/task status and events 5–6
commit together (`app/workers/orchestrator.py:81-83`). They are not best-effort logs: if the
transaction fails, neither the state nor the event exists. Exception: when the finish
transaction itself fails, `_finish_failed` closes the row and writes event 4 in separate fresh
transactions (executor.py:745-810).

Evidence of restart survival (everything read back through a fresh engine/session after the
original is disposed): `tests/test_plugins_orch_db.py:128`
(`test_three_step_run_is_python_only_and_fully_traced`, fresh engine at :137) and
`tests/test_plugins_demos_db.py:200` (engine disposed, then the demo assertions at :241-362 read
durable rows only).

## 5. What is stored: redaction profiles and bounds

| Profile (redact.py:1-18) | Applied to | Rules |
|---|---|---|
| `preview` | input preview, config, event details, step summary, side effects, every `error_message` | key redaction with the full word list incl. bare `key`, `auth`, `session`, `pass` (:39); prefixed token patterns (bearer, basic, `sk-`, GitHub, Slack, AWS, JWT, PEM, `password=`…, :53-63); generic long hex/base64 (:65-69); depth 6 / 50 items / 500 chars (:138-182) |
| `data` | the stored execution output (later steps can reference it) | strong credential key words and prefixed patterns only; no entropy patterns (a computed sha256 survives); no depth bounding (:10-13) |
| both | URL userinfo → `scheme://[REDACTED]@host` (:52, :129); U+0000 → U+FFFD (:128) | |

`bounded_preview(value, max_bytes)` retries with smaller bounds (50/500/6 → 20/200/4 → 10/80/3 →
5/40/2) and falls back to `{_truncated, _bytes}` (redact.py:197-204).

| Setting (`app/core/config.py`) | Default | Range | Bounds |
|---|---|---|---|
| `PLUGINS_MAX_EVENT_DETAIL_BYTES` (:519) | 2048 | 256–4096 | finished-event detail; step summary = `min(this, 4096)` (task_runner.py:139, :238); orch step output is capped at 8192 bytes anyway (`MAX_OUTPUT_BYTES`, task_store.py:51) |
| `PLUGINS_MAX_INPUT_PREVIEW_BYTES` (:521) | 4096 | 256–65536 | `executions.input_preview`, `config` (executor.py:498-499) |
| `PLUGINS_MAX_STORED_OUTPUT_BYTES` (:523) | 262144 | 1024–8000000 | larger outputs keep digest + preview only (executor.py:682-687) |
| `PLUGINS_EXECUTION_RETENTION_DAYS` (:525) | 180 | 7–3650 | declared; not read by code in Phase 2 (§6) |

Raw inputs are never stored: only `input_digest` (sha256 of canonical JSON), refs and the
redacted preview. Exception text is never stored (class names and `PluginError` codes only).
Evidence: `tests/test_plugins_executor_db.py:200`, `tests/test_plugins_review_db.py:167`,
`tests/test_plugins_runtime_unit.py:34-74`, `tests/test_plugins_review_unit.py:39-70`.

## 6. Retention

| Data | Phase 2 | |
|---|---|---|
| `plugins.executions` | `purge_old_executions` (180 days, finished, run finished) exists, **not scheduled** | executor.py:928-948 |
| `orch.task_events`, `orch.tasks/steps` | no purge job in Phase 2 code | PROPOSED: align with execution retention, keep events of runs referenced by audit |
| `ai.usage` | no purge job in Phase 2 code; needed for budgets (month to date) | PROPOSED: keep ≥ the budget period |
| Workflow versions, plugin versions | never deleted (triggers) | 0041:46-71, 0042:33-45 |

## 7. Observatory API (`/api/v1/observatory`, read-only)

Router `app/api/v1/observatory.py:49`, mounted at `app/api/router.py:94`. Signed-in users only;
admin = `role.name == "admin"` (:54-55). Anything not visible answers 404 (existence not revealed).

| Route | Line | Scope rule |
|---|---|---|
| `GET /runs?workflow_id&status&all&limit&offset` | :190 | own tasks; `all=true` honoured for admins only |
| `GET /runs/{run_id}` | :228 | owner or admin; steps, every event, executions, AI calls (`run_id` or one of its executions) with totals |
| `GET /traces/{correlation_id}` | :291 | 404 unless the caller owns a task or execution in it (or is admin); a non-admin sees only their own tasks, executions and AI calls (:314-335); `parent_links_complete` = every parent uuid resolves and roots ≤ max(1, runs) (:336-340) |
| `GET /executions?plugin_id&status&run_id&python_only` | :356 | own executions; `python_only` uses the live definition (an `ai.usage` row references the execution), the same as `/analytics` |
| `GET /executions/{id}` | :394 | owner or admin; redacted preview only, never raw inputs; `ai_usage_ids` |
| `GET /ai-calls?purpose&category&provider&run_id&execution_id&correlation_id&since&until` | :428 | non-admin: calls whose `run_id` is an own task or `execution_id` an own execution (metrics.py:64-78); admin: all, incl. chat/devops |
| `GET /analytics?since&until&workflow_id` | :473 | `scope = own | all`; see [AI_INVOCATION_ATTRIBUTION.md](AI_INVOCATION_ATTRIBUTION.md) §8 |

AI call rows show `null` tokens when `tokens_known` is false and `null` cost when cost is unknown
or still `reserved` (observatory.py:103-130). Evidence: `tests/test_plugins_api_db.py:98`,
`:163`, `:180`.
