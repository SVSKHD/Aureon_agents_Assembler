# 08 — Database & API design (PROPOSED)

Production migration head: **0039** (VERIFIED `public.aureon_alembic_version`, 2026-12-22). Phase 1 branch adds 0040.
All migrations additive, nullable columns, reversible downgrade; new tables added to the test `db_clean` truncate list
(deploy note, `docs/deploy-automation.md`). Prefix: all new routes under `/api/v1/` (today ~209 v1 vs ~146 non-v1 routes).

## 1. Migrations by phase
| Id | Phase | Content |
|---|---|---|
| 0040 | 1 | `trading.backtest_runs`: lease_owner, lease_expires_at, heartbeat_at, attempts (+ index) — on branch, **not applied** |
| 0041 | 2 | `plugins.plugins(id, namespace, description, tags, created_at)`, `plugins.plugin_versions(plugin_id, version, kind, input_schema, output_schema, limits, execution, origin, ai_usage, content_sha256, status, approved_by, approval_request_id, revoked_at, revoke_reason)`, `plugins.plugin_usage(day, plugin_id, version, calls, ok, failed, avg_ms)` |
| 0042 | 2 | tracing: `orch.tasks` + trace_id, workflow_version_id, trigger_kind, inputs, budget, parent_task_id; `orch.task_events` + trace_id, span_id, seq, prev_hash, hash; `obs.spans(span_id, trace_id, parent_span_id, kind, name, task_id, step_id, started_at, ended_at, status, attrs jsonb)` |
| 0043 | 2 | `ai.usage` + user_id, task_id, step_id, trace_id, span_id, workflow_version_id, plugin_id, provider, purpose, optional, prompt_hash, replayed_from, cost_known (indexes on trace_id, task_id) |
| 0044 | 3 | `orch.workflows`, `orch.workflow_versions`; `orch.task_steps` + step_key, plugin_id, plugin_version, depends_on, condition, optional, checkpoint, input_digest, lease_owner, locked_until, span_id |
| 0045 | 3 | `sandbox.runs(id, step_id, plugin_version, image_digest, runtime, limits, exit_code, cpu_ms, max_rss_kb, wall_ms, net_bytes, stdout_tail, status)`; `secrets.grants(plugin_version, secret_name, approved_by)` |
| 0046 | 4 | `plugins.capability_requests`, `plugins.generation_jobs` (link to sandbox validation runs + approval) |
| 0047 | 5 | `obs.ai_operation_signatures`; `ai.approvals` frozen (read-only view over audit engine), drop later |
| 0048 | 7 | `research.datasets`, `research.dataset_versions`, `research.dataset_splits`, `research.detector_runs`, `research.reviews`; `backtest_runs` + dataset_version_id, split, walkforward_window |
| later | 7/8 | bars consolidation views `aureon.v_bars`, `mt5.v_bars` over `trading.market_candles`; `mt5.bars` epoch cleanup (data fix, owner approval) |

## 2. API (new)
| Route | Phase | Notes |
|---|---|---|
| `GET /api/v1/plugins`, `/plugins/{id}`, `/plugins/{id}/versions/{v}` | 2 | discovery; schemas; reuse stats |
| `POST /api/v1/plugins/{id}/versions/{v}/revoke` | 2 | admin, re-auth, audited |
| `GET /api/v1/observatory/runs`, `/runs/{id}`, `/runs/{id}/stream` (SSE), `/ai/calls`, `/ai/summary`, `/ai/replacement-candidates` | 2/5 | read-only |
| `POST /api/v1/workflows`, `GET /workflows`, `POST /workflows/{id}/versions` (compile), `POST /workflow-versions/{id}/approve` → approval engine | 3 | definitions & versions |
| `POST /api/v1/workflow-versions/{id}/runs` (Idempotency-Key) | 3 | creates `orch.tasks` |
| existing `/api/v1/orchestrator/tasks*` | – | unchanged; gains fields |
| `POST /api/v1/builder/compose` (intent → draft definition), `POST /builder/capability-requests` | 4 | AI, traced, budgeted |
| `POST /api/v1/research/datasets` (upload), `GET /datasets`, `/datasets/{id}/versions`, `/replay/{run}`, `/reviews` | 7 | research only |

## 3. RBAC
Existing: roles admin/user (VERIFIED `alembic 0002:36`), orchestrator JWT scopes (user = `agents:read`, admin = all,
`app/orchestrator/scopes.py:35-40`). Add scopes: `plugins:read`, `plugins:admin`, `workflows:read|write|run`,
`observatory:read`, `research:read|write`, `builder:use`. Plugin approval, revocation, secret grants: admin + re-auth.

## 4. Phase 2 status (branch `feat/phase2-plugin-registry`)
The planned numbering above was not followed one-to-one. Actual migrations (all additive, reversible):

| Actual | File | Content | Planned counterpart |
|---|---|---|---|
| 0041 | `alembic/versions/20261223_0041_plugin_registry.py` | schema `plugins`: `plugins`, `plugin_versions` (immutability trigger), `executions`; grants | 0041 (no `plugin_usage`; no `approved_by` / `approval_request_id` / `revoked_at` columns: lifecycle columns + audit events instead) |
| 0042 | `alembic/versions/20261223_0042_orch_trace_workflows.py` | `orch.tasks` + workflow_id/version, correlation_id; `orch.task_steps` + plugin_id/version; `orch.task_events` + event_uuid, parent_event_uuid, correlation_id, execution_id, plugin id/version, status, duration_ms; `orch.workflows`, `orch.workflow_versions` (immutable) | 0042 tracing (no `obs.spans`, no hash chain) + the workflow tables planned for 0044 |
| 0043 | `alembic/versions/20261223_0043_ai_usage_attribution.py` | `ai.usage` + provider, response_model, tokens_known, cost_known, correlation/workflow/run/step/execution ids, purpose, necessity, category, retry_count | 0043 (no user_id, prompt_hash, replayed_from) |

0044–0048 remain PROPOSED (renumbering is expected). Implemented endpoints (all under `/api/v1`, mounted at
`app/api/router.py:91-94`):

| Route | Auth |
|---|---|
| `GET /plugins`, `/plugins/discover`, `/plugins/usage`, `/plugins/{id}`, `/plugins/{id}/versions`, `/plugins/{id}/versions/{v}` | signed in (usage and discovery reuse owner-scoped) |
| `POST /plugins/{id}/versions/{v}/lifecycle` | admin + CSRF, audited (replaces the planned `/revoke`) |
| `GET /workflows`, `/workflows/{id}`, `/workflows/{id}/versions`, `/workflows/{id}/versions/{v}` | signed in |
| `POST /workflows/{id}/versions` | admin + CSRF, audited |
| `POST /workflows/{id}/versions/{v}/runs` (Idempotency-Key) | signed in + CSRF; creates an ordinary `orch.tasks` row |
| `GET /observatory/runs`, `/runs/{id}`, `/traces/{correlation_id}`, `/executions`, `/executions/{id}`, `/ai-calls`, `/analytics` | signed in, owner-scoped, admin sees all |

No new scopes were added (§3 stays PROPOSED); access uses the existing admin/user roles and
`scopes_for_role`. Details: [PLUGIN_REGISTRY](PLUGIN_REGISTRY.md), [EXECUTION_TRACING](EXECUTION_TRACING.md).
