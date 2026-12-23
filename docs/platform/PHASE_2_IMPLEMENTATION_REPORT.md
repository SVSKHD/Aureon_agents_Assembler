# Phase 2 implementation report: shared Python plugin registry, execution contracts, durable tracing

**Status: implemented and validated locally. Not deployed, not pushed.** No production migration
was applied. Test evidence: [PHASE_2_TEST_REPORT.md](PHASE_2_TEST_REPORT.md). Acceptance:
[PHASE_2_ACCEPTANCE_MATRIX.md](PHASE_2_ACCEPTANCE_MATRIX.md).

| Repo | Branch (local only) | Base | Head |
|---|---|---|---|
| Backend `Aureon_agents_Assembler` | `feat/phase2-plugin-registry` | Phase 1 `fix/phase1-stabilization` b580a0e (itself on origin/main 01ee9ae) | see the test report |
| Frontend `ASTRA-FRONTEND` | `feat/phase2-contracts` | Phase 1 `fix/phase1-integrity` f09477b (on dev02 f12afea) | 411f292 |

## Summary

- **Plugin = an evolved `ActionSpec`.** It is a typed, versioned and immutable capability with
  declared safety, provenance and lifecycle ([PLUGIN_CONTRACT.md](PLUGIN_CONTRACT.md)). The
  registry lives in Postgres (`plugins.*`, migration 0041) and is synced from code at startup,
  idempotently and never fatally ([PLUGIN_REGISTRY.md](PLUGIN_REGISTRY.md)).
- **Library.** 44 built-in deterministic Python capabilities plus 5 future contracts that cannot
  run ([SHARED_CAPABILITY_CATALOG.md](SHARED_CAPABILITY_CATALOG.md), generated from code). They
  wrap the existing indicators, structure detection, strategies, spreadsheet parsing and Freefall
  actions rather than duplicating them.
- **Execution.** Plugin steps run *inside the existing orch engine*. A workflow run is an
  `orch.tasks` row and each plugin step is an `orch.task_steps` row pinned to an exact version.
  A trusted in-process executor records every attempt durably in `plugins.executions`
  ([EXECUTION_CONTRACT.md](EXECUTION_CONTRACT.md)).
- **Tracing.** One chain from workflow version to run, step, plugin version, execution, AI call
  and artifact, built on the existing `orch.task_events` (migration 0042) with event ids, parent
  links and correlation ids ([EXECUTION_TRACING.md](EXECUTION_TRACING.md)).
- **AI attribution.** Every `ai.usage` row now records provider, requested and answering model,
  workflow/run/step/execution, purpose, necessity, category, retry count, and whether tokens and
  cost are known (migration 0043). The Claude CLI is recorded for the first time. No new gateway
  ([AI_INVOCATION_ATTRIBUTION.md](AI_INVOCATION_ATTRIBUTION.md)).
- **Zero-token demos.** Workflows A, B (JSON and Excel) and C ran 33 executions with 0 model calls,
  and 9 plugins are shared across workflows ([ZERO_TOKEN_EXECUTION_REPORT.md](ZERO_TOKEN_EXECUTION_REPORT.md)).
- **TD-07 / TD-08.** There is now a reproducible containerized test baseline
  (`scripts/ops/test-baseline.sh`) with 0 failing tests on the base. The CI deploy gate is
  prepared in `scripts/ops/deploy-poll.sh` but not installed (`docs/ops/test-baseline.md`).

## Existing infrastructure reused, not replaced

| Existing | How Phase 2 uses it |
|---|---|
| `ActionSpec` / `ACTIONS` (app/orchestrator/actions.py) | Contract model for plugins. The 3 Freefall actions are wrapped as worker-mode plugins (`app/plugins/adapters/orch_actions.py`). The ACTIONS catalogue is unchanged. |
| Orch engine `orch.tasks/task_steps/task_events` (0036) | The workflow run, step, retry, lease, recovery and event engine. `create_task` accepts pinned plugin steps; `_dispatch` routes `agent_id="plugins"`; `_event` gains optional trace fields; Freefall paths are unchanged. |
| Approvals (`ApprovalGate`, kind `orch.step`) and audit (`app/services/audit.py`) | Approvals are unchanged. Plugin lifecycle changes are audited as `plugin_lifecycle_*`. |
| Claude gateway, `PgUsageStore`, budgets and pricing | Attribution columns are filled from a contextvar. Budgets, caps and pricing are unchanged, except that Claude CLI rows are recorded but never budgeted. |
| `ai.artifacts` + versions | Plugin artifact drafts are stored as ordinary artifacts owned by the run's user. |
| Auth, CSRF, `Page`, UI manifest conventions | All new routes follow them (`tests/test_route_auth.py`, `tests/test_ui_manifest.py`). |
| Indicators, strategies, structure, `chat_attachments.spreadsheet_text` | Wrapped by adapters, not copied (output equality is asserted in tests). |

**Stay independent (deliberately):**
- the agents registry `app/agents/registry.py`, which covers agents, not capabilities;
- the scheduler `TASKS`, which covers periodic jobs (plugin retention is not scheduled yet);
- the AI tool registry, which holds model-facing tools.

Merging these would mix three different lifecycles. Plugins can wrap them later through adapters.

## New and modified source files (backend, b580a0e..HEAD)

**New:**
- **Plugins core:** `app/plugins/{contract,context,catalogue,registry,discovery,executor,redact,workflows,metrics,demos}.py`
- **Library and adapters:** `app/plugins/library/{types,common,ingestion,transform,analysis,text,reporting}.py`, `app/plugins/adapters/{research,documents,orch_actions,future}.py`
- **API:** `app/api/v1/{plugins,workflows,observatory}.py`, `app/schemas/plugins.py`
- **Models and AI:** `app/models/plugins.py`, `app/ai/attribution.py`
- **Migrations:** `alembic/versions/20261223_004{1,2,3}_*.py`
- **Scripts:** `scripts/ops/{plugin-catalogue.py,phase2-demo-report.py,test-baseline.sh,test-baseline.Dockerfile}`

**Modified:**
- **Orchestrator:** `app/orchestrator/{task_store,task_runner}.py`, `app/workers/orchestrator.py`
- **App wiring:** `app/main.py`, `app/api/router.py`, `app/core/config.py` (`PLUGINS_*`)
- **Models:** `app/models/{orch,ai,__init__}.py`
- **AI layer:** `app/ai/{budget,gateway,chat,assist,voice}.py`, `app/ai/providers/{base,gemini,openai}.py`
- **AI call sites:** `app/integrations/claude_cli.py`, `app/services/claude_review.py`, `app/agents/research/ai.py`, `app/music/recommend.py`, `app/api/v1/kratos_ai.py`
- **Ops:** `deploy/sql/roles.sql`, `scripts/ops/deploy-poll.sh` (CI gate, not installed)

**Tests (new):**
- `tests/test_plugins_{library_unit,kit,runtime_unit,registry_db,executor_db,orch_db,api_db,catalogue_db,catalogue_doc,demos_db,demos_unit,review_unit,review_db,review_api_db}.py`
- `tests/test_ai_attribution_{unit,db}.py`
- CI gate tests in `tests/test_v161_deploy_scripts.py`
- TD-08 fixes to existing date- and environment-dependent tests

**Frontend (new or modified):**
- `src/api/{openapi.json,schema.d.ts}` (341 → 360 paths)
- `src/services/{plugins,workflows,observatory}.ts`
- `src/features/observatory/contracts.ts` and tests

## Database migrations (head 0040 → 0043; prod is at 0039)

| Rev | File | Adds |
|---|---|---|
| 0041 | `20261223_0041_plugin_registry.py` | schema `plugins`: `plugins`, `plugin_versions` (immutability trigger), `executions`; grants (DELETE only on executions) |
| 0042 | `20261223_0042_orch_trace_workflows.py` | trace columns on `orch.tasks/task_steps/task_events` (event_uuid unique, parent, correlation, execution, plugin id and version, status, duration); `orch.workflows`, `orch.workflow_versions` (immutable trigger) |
| 0043 | `20261223_0043_ai_usage_attribution.py` | `ai.usage` attribution columns with defaults and CHECK constraints (purpose, necessity, category, provider), plus indexes |

All are additive with defaults, so Phase 1 code runs unchanged on the 0043 schema. Up, down to
0040 and up again were tested on a fresh database. `alembic check` shows only the pre-existing
`trading.instruments` index drift. Planned numbering in [08-database-and-api.md](08-database-and-api.md)
is reconciled there.

## API endpoints (all authenticated; typed response models; x-ui metadata)

| Method and path | Auth |
|---|---|
| GET `/api/v1/plugins`, `/plugins/{id}`, `/plugins/{id}/versions`, `/plugins/{id}/versions/{v}` | user (`source_ref` and `changed_by` for admins only) |
| GET `/api/v1/plugins/discover` | user (reuse counts scoped to the caller) |
| GET `/api/v1/plugins/usage` | user: own executions; admin: all |
| POST `/api/v1/plugins/{id}/versions/{v}/lifecycle` | admin + CSRF |
| GET `/api/v1/workflows`, `/{id}`, `/{id}/versions`, `/{id}/versions/{n}` | user |
| POST `/api/v1/workflows/{id}/versions` | admin + CSRF |
| POST `/api/v1/workflows/{id}/versions/{n}/runs` | user + CSRF + `Idempotency-Key` |
| GET `/api/v1/observatory/runs`, `/runs/{id}`, `/traces/{correlation_id}`, `/executions`, `/executions/{id}`, `/ai-calls`, `/analytics` | user: own data only, other users' items return 404; admin: all |

No endpoint returns handler source, filesystem paths, secrets or raw inputs. Only redacted,
bounded previews are returned.

## Registered capability inventory

There are 49 specs, all at version 1.0.0:
- 41 are `active`: built-in, in-process, with test evidence.
- 8 are `draft`: the 3 worker-mode `orch.freefall.*` wrappers and the 5 future contracts
  (`net.fetch`, `net.browser.render`, `html.extract`, `gmail.search`, `gmail.draft`).

Full table: [SHARED_CAPABILITY_CATALOG.md](SHARED_CAPABILITY_CATALOG.md).

## Review and defect resolution

An independent review of the merged runtime (bbbf5d6) reproduced 4 defects (2 high, 2 medium) and
reported 4 lower-severity issues. All of them were fixed with regression tests that failed before
the fix (merge 0896c17):
- executions stuck `running` when the finish transaction failed (e.g. U+0000 in output);
- a late finish overwriting recovery's verdict;
- raw values in stored error messages;
- redaction gaps (URL credentials, `pwd`, `dsn`, and similar);
- cross-user reuse counts in discovery;
- frozen python-only metrics;
- a concurrent same-key run start returning 409;
- eligibility not requiring built-in trust and creation method.

A documentation pass found further inconsistencies, fixed in b94f8b8:
- model refusals left out of AI totals;
- `running` executions counted in ratio denominators;
- the execution `python_only` filter reading the snapshot column;
- the retention setting being ignored;
- a missing UPDATE grant on `orch.workflows`.

Integration fixes made by the coordinator:
- Claude CLI cost is recorded but not budgeted (bb5fe3f), so subscription reviews cannot use up
  the `reserve` budget;
- `roles.sql` covers the `plugins` schema;
- `ai_usage_for` sums known tokens only;
- the baseline runner cleans up its container on SIGTERM.

## Remaining technical debt

| # | Item | Severity | Owner/phase |
|---|---|---|---|
| P2-D1 | The checksum covers the handler's own source, not helper modules. Helper changes are caught by per-plugin tests only. | medium | Phase 3: hash the module closure and require a version bump |
| P2-D2 | In-process timeout abandons the thread; there are no hard CPU/memory limits. | medium | Phase 3 sandbox |
| P2-D3 | Regex polynomial backtracking is bounded only by input length. | low | Phase 3: regex engine with timeouts |
| P2-D4 | Plugins that need approval are refused, because there is no plugin approval flow. | by design | Phase 3, through the existing `ApprovalGate` |
| P2-D5 | `orch.freefall.task.cancel` needs a "stop" side-effect class. It is not executable in Phase 2. | low | Phase 3 |
| P2-D6 | `purge_old_executions` is ready but not scheduled. | low | Before production volume |
| P2-D7 | Discovery reads capabilities from the plugin row (highest version), not per version. | low | Phase 3 |
| P2-D8 | Idempotent replay is checked before eligibility, so it returns the *recorded* result of a since-revoked version. Nothing executes. | low | documented |
| P2-D9 | The ad-hoc `/orchestrator/tasks` create has the same IntegrityError → 409 race fixed for workflows. This is a pre-existing pattern. | low | Phase 3 |
| P2-D10 | `PluginContext.record_side_effect` and `artifact_refs` are unused by built-ins. | info | Phase 3 |
| P2-D11 | The API has three error body shapes; the frontend maps them all. | low | Phase 6 (Astra Studio) |
| P2-D12 | The agent activity view (audit events) carries no correlation id, so there are no trace links in the UI yet. | info | Phase 5 Observatory |
| P2-D13 | openpyxl runs without defusedxml. A custom zip/XML/DTD guard runs first. | low | dependency decision |
| P2-D14 | Gateway errors still settle at $0, now flagged `cost_known=false` (existing behaviour kept). | info | owner decision |
| TD-07 | The CI gate is prepared, not installed. GitHub branch protection is not verified (owner action). The commit that installs the gate is itself deployed ungated. | medium | owner |
| TD-08 | Nightly CI runs a Postgres 16 server and client while production is 17. The frontend has no CI. | low | owner |
| TD-01 | `/api/v1/writing/config` and `/suggest` are missing in the backend. | low | Phase 6 |
| Phase 1 | Stabilization (0040, leases, orchestrator-worker profile) is still awaiting deployment approval. | — | owner |

## Phase 3 readiness

Phase 3 can be built on these contracts without redesigning them. Extension points and fixed
constraints: [PHASE_3_HANDOVER.md](PHASE_3_HANDOVER.md). Phase 3 has not been started.
