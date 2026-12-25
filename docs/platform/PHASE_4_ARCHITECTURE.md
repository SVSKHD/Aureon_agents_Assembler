# Phase 4: Dynamic Agent Builder architecture

AI designs, Python executes, humans control. The builder turns a requirement into reuse of an
approved workflow, a deterministic composition of active plugins, an AI-designed workflow
proposal, or a capability spec for a missing plugin. AI is optional at every step and is never
used when deterministic reuse or composition answers the requirement. A generated plugin stays a
controlled draft artifact: it is never imported or executed by the API process or a trusted
worker, and executable testing and activation stay blocked until approved gVisor isolation exists.

## 0. Baseline (verified 2026-12-24)

| | Brief | Verified |
|---|---|---|
| Backend `main` | 29113ef | **c9c6beb**: owner merged Places PR #89 (21:17Z 2026-12-23). Deploy log `backend OK c9c6bebec580`. |
| Frontend `dev02` | 13feb2d | **5135878**: owner merged Places (#136) and Fitness 3D (#140). Release `51358785d257`. |
| Migration head | 0049 | **0050** (`places`) |
| Plugins | 45 active, 9 draft | **53 active** (45 + 8 `places.*` built-ins), 9 draft. `closure --check` exit 0. All 45 released lock entries byte-identical to 29113ef; 8 added. |

So the Places checksum conflict was resolved before merge, and Phase 4 started at migration 0051; it was renumbered 0052 when Learning Studio (PR #95) took 0051 on `main` first.
Development branches: backend `feat/phase4-agent-builder` (worktree `/home/svskhd8/work/aureon-phase4`),
frontend `feat/phase4-agent-builder` (worktree `/home/svskhd8/work/astra-phase4`).

## 1. Implementation map

### 1.1 Reused as is (no duplication)

| Need | Existing component |
|---|---|
| Plugin search and ranking | `app/plugins/discovery.py` (`Query`, `discover`, `capability_match`, `compatibility`, `reuse_counts`); `GET /api/v1/plugins/discover` |
| Workflow definitions | `app/workflows/definition.py` `WorkflowDefinitionV2` (sequential, parallel, `when`, `trigger_rule`, `foreach` with `max_items`, `$first`, retry, `on_failure`) |
| Deterministic validation of proposals | `app/plugins/workflows.py` `compile_v2` (dry run, no writes) over `app/workflows/compiler.py` |
| Immutable workflow versions | `workflows.create_version` (dedupe by sha256) + trigger `workflow_versions_immutable` |
| Execution | `POST /api/v1/workflows/{id}/versions/{v}/runs`, runtime controls, traces, artifacts (Phase 3) |
| Plugin draft storage | `registry.import_bundle` (stores bytes, creates a `draft` row, imports and runs nothing) |
| Plugin lifecycle | `LIFECYCLE_MOVES`, `registry.validate`, `request_approval`, `transition`, `activation_problems` |
| Approvals | `app/services/approvals.py` `ApprovalGate` (hash-chained events, artifact binding, drift → `invalidated`, quorum, re-auth, self-approval rules); `/api/v1/approvals/*` |
| AI calls | `app/ai/gateway.py` `ClaudeGateway.call` (budget reserve/settle, redaction, python-only guard); `app/ai/assist.py` JSON parsing pattern |
| AI attribution | `app/plugins/context.py` `ai_purpose`, `AiPurpose.{requirement_interpretation, workflow_generation, capability_generation}`, `TraceContext`; `ai.usage`; `app/ai/attribution.py` `ai_usage_for`, `forbid_model_calls` |
| Static code checks | `app/plugins/validation.py` `scan_source` / `scan_bundle` (AST policy), `Manifest.problems`, `build_bundle` / `parse_bundle`; `app/plugins/schema_check.py` `bounded_validator` |
| Secret patterns | `app/plugins/redact.py` `_STRONG_PATTERNS`, `_WEAK_PATTERNS`; `app/ai/redact.py` |
| Python-only enforcement | `app/ai/python_only.py`, compiler `python_only_ai_plugin`, `resolve_policy` |
| UI | Astra runtime dialog, `StepDag`/`dag.ts`, `GlassDialog`, `MiniDialog`, `SegmentedControl`, `CheckBox`, service/idempotency conventions, `LoadState` |

### 1.2 Extended

| Component | Extension | Why it is safe |
|---|---|---|
| `ai.usage` budget CHECK | adds `builder` | additive; downgrade keeps rows (NOT VALID) |
| `app/ai/budget.py` `_agent_cap` | `builder` → `BUILDER_AI_BUDGET_USD` (like `places`) | budget.py is not in any plugin closure |
| `audit.approval_policies` | `builder.workflow`: self-approval **off**, re-auth, risk high (`plugin.version` is left as Phase 3 resolves it) | new kind only; inserted only if absent |
| `app/plugins/validation.py` | none: generated-code rules live in `app/builder/static_validation.py` and call the existing scanners | no shared-module edit |
| Astra header More menu, `/builder` command, `?view=builder` | a `builder` dialog (no new tab) | same as the Phase 3 runtime |

### 1.3 New

| Module | Workstream | Responsibility |
|---|---|---|
| `app/builder/settings.py` | shared | `BUILDER_ENABLED`, `BUILDER_AI_ENABLED`, budget, limits (own settings module: `app/core/config.py` is in a plugin closure) |
| `app/builder/contracts.py` | shared | all cross-workstream shapes (Resolution, CompileReport, CapabilitySpec, PluginPackage, StaticReport, stages) |
| `app/models/builder.py` + migration **0052** | shared | schema `builder` |
| `app/builder/vocabulary.py` | A | requirement vocabulary: phrases → capability tags, known patterns → workflows, known gaps |
| `app/builder/resolver.py` | A | deterministic resolution (no AI, ever) |
| `app/builder/composer.py` | B | deterministic recipes → v2 definitions; `validate_definition` (dry-run compile + blocked steps); user edits |
| `app/builder/designer.py` | B | AI workflow design with compiler feedback (bounded attempts, minimal context) |
| `app/builder/generator.py` | C | CapabilitySpec from a gap; AI generation of a package; server-built manifest; bundle |
| `app/builder/static_validation.py` | D | the deterministic validation pipeline for generated packages |
| `app/builder/lifecycle.py` | E | `builder.workflow` approval kind (publish on approval), plugin proposal stages, invalidation |
| `app/builder/ai.py` | F | the builder's only path to a model: gate chain, attribution rows, bounded attempts, daily limit, duplicate prevention |
| `app/builder/service.py`, `app/api/v1/builder.py`, `app/schemas/builder.py` | integration | ownership-scoped API |
| Astra `src/features/builder/*`, `src/services/builder.ts` | G | Agent Builder workspace |

### 1.4 Database (migration 0052)

Schema `builder` (app/models/builder.py): `requirements`, `workflow_proposals`,
`plugin_proposals`, `ai_calls`, `requirement_mappings`, `write_requests` (the Idempotency-Key
of every builder write: same key + same body = replay of the stored result; another body = 409).

- Ownership: `owner_user_id` on every row except `requirement_mappings`, which is scoped through
  its `source_proposal_id` (the resolver joins the proposal and uses only the caller's own
  mappings). Published workflows are shared catalogue rows with neutral ids
  (`builder.wf_<12 hex of the proposal id>`) and a neutral composed title.
- Immutability: trigger `builder.forbid_proposal_content_change` refuses content changes to
  proposals; generated files, manifest, bundle, provenance and the static report can be set
  once (NULL → value). Edits and regenerations create a new revision row.
- Grants (migration 0052 and `deploy/sql/roles.sql` §4c, `builder` in the DML schemas): app
  role `SELECT, INSERT` on requirements, ai_calls, requirement_mappings, write_requests
  (append-only; the one exception is `UPDATE (workflow_proposal_id)` on ai_calls, which trigger
  `ai_calls_link_once` lets go NULL → proposal once); `SELECT, INSERT, UPDATE` on proposals; never DELETE or TRUNCATE (a user's rows go
  with the user through `ON DELETE CASCADE`); read-only role `SELECT`.
- Rollback: a downgrade with rows moves the six tables and the trigger function into
  `aureon_rollback_kept` as `builder_*`. The keys that leave `builder` are recorded and
  dropped, so kept data pins nothing outside the keep (Phase 3 convention). The next upgrade
  moves the tables back unchanged and re-adds the keys.

### 1.5 API (`/api/v1/builder`, UI module `builder`)

All routes need a signed-in user; every POST needs CSRF and an `Idempotency-Key`. Rows of other
users answer 404 (admins included, except where noted). `BUILDER_ENABLED=false` → 503
`builder_disabled` (except `GET /status`).

| Method | Path | Purpose |
|---|---|---|
| GET | `/status` | enabled flags, AI availability (gate state), sandbox availability, budget left (unknown if not measurable) |
| GET | `/capabilities` | deterministic discovery: `q` (text), `capability`, plus Resolution-style matches; no persistence |
| POST | `/requirements` | `{text, params, ai_mode}` → requirement + Resolution (deterministic) |
| GET | `/requirements`, `/requirements/{id}` | history and detail (resolution, proposals, plugin proposals, AI usage) |
| POST | `/requirements/{id}/proposals` | `{mode: "reuse"\|"compose"\|"ai"}` → workflow proposal (AI only when allowed and needed) |
| GET | `/proposals/{id}` | definition, compile report, graph layout data, status, approval |
| POST | `/proposals/{id}/revisions` | `{definition}` user edit → new revision, validated |
| POST | `/proposals/{id}/submit` | file a `builder.workflow` approval (admin approves via `/api/v1/approvals`) |
| POST | `/requirements/{id}/gaps/{gap_key}/spec` | CapabilitySpec (deterministic) → plugin proposal `spec_ready` |
| POST | `/plugin-proposals/{id}/generate` | AI generation (when allowed) → static validation |
| GET | `/plugin-proposals/{id}` | spec, source, manifest, tests, static report, sandbox availability, stage |
| POST | `/plugin-proposals/{id}/register` | admin only: import as a registry `draft` (stage `sandbox_validation_pending`) |
| GET | `/usage` | builder AI calls (creation cost) and the runs of published workflows (execution cost) |

Runs use the existing execution API.

### 1.6 Security boundaries

1. Generated source is data. It is parsed with `ast.parse` and zipped; it is never imported,
   `exec`'d or run by the API, the orchestrator worker or tests. Executable tests need the
   sandbox at `runsc`; today they are `blocked: sandbox_unavailable`.
2. The server builds every manifest of a generated plugin: `trust=untrusted`,
   `creation_method=ai_generated`, `ai_usage=none`, `execution_mode=sandbox`, `network=none`,
   `filesystem=none`, no secrets, no permissions, `side_effect=none`. Model output cannot set
   these.
3. AI output is untrusted input: parsed as JSON, validated by pydantic, then by the compiler or
   static validation. Invented plugins, unknown versions, cycles, unbounded loops,
   incompatible schemas, unauthorised permissions, undeclared side effects, invalid resources and
   network access are refused.
4. Approvals bind to content (definition sha256, plan sha256, plugin pins with checksums,
   permissions, evidence). Any drift invalidates the approval before anything is published. The
   approver must differ from the requester.
5. Only admins register a draft in the plugin registry; nobody can activate a generated plugin
   without sandbox evidence, which cannot exist without approved isolation.
6. AI off is absolute: `BUILDER_AI_ENABLED=false` or `ai_mode=off` means no model call (checked
   before any prompt is built; tests run under `forbid_model_calls`).

### 1.7 Workstream dependencies

```
contracts (settings, contracts.py, models, 0052)
  ├─ A resolver ───────┐
  ├─ F ai ─────────────┼─ B composer/designer ─┐
  ├─ D static ── C generator ──────────────────┼─ integration (service, API, OpenAPI) ─ G Astra
  └─ E lifecycle ───────────────────────────────┘                                   └─ H audit
```

A, D, E and F only need the contracts. B and C call F through its interface
(`app/builder/ai.py`) and are tested with a fake gateway.

## 2. Interfaces (as built)

See `app/builder/contracts.py` for every data shape. Function contracts:

### A. `app/builder/resolver.py` (+ `vocabulary.py`)
- `normalize(text)`, `requirement_key(text, params)` (sha256 of the normalised text with values
  replaced by typed placeholders + param names/types; variations of one requirement share a key).
- `async resolve(db, *, text, params, ai_mode, user_id, ai_block, settings) -> Resolution`.
  Mappings → known patterns (a workflow is proposed only if its pins cover every need) →
  catalogue suggestions (≤ 0.5, never decide) → needs via `discovery.rank` → gaps (a draft that
  declares the capability blocks regeneration) → params (structured win; text spans recorded) →
  ambiguity → outcome and `AiDecision`. Never calls a model.

### B. `app/builder/composer.py`, `designer.py`
- `compose_plan(resolution, *, params, plugins, title, description) -> ComposeResult`
  (definition or exact missing parameters / problems); `compose(...) -> dict | None`.
- `async validate_definition(db, definition, *, settings, generated_namespace, builder_policy)
  -> CompileReport` (never raises; builder policy: python_only, max_ai_calls 0, bounded budget,
  no write side effects, no network; generated drafts are `blocked_steps`).
- `proposal_status(report)`, `apply_edit(base, patch)`, `load_plugin_facts(db)`.
- `async design(db, ai, *, user_id, ai_mode, requirement_id, correlation_id, resolution, plugins,
  settings, builder, requirement_text, params) -> DesignResult` (reuses an identical earlier
  valid design with 0 calls; at most `BUILDER_AI_MAX_ATTEMPTS` calls with compiler feedback).

### C. `app/builder/generator.py`
- `spec_for_gap(gap, *, namespace, requirement_text, searched, composition_considered,
  reserved_ids) -> CapabilitySpec` (refuses `generation_not_allowed`, `plugin_id_reserved`).
- `async generate(db, ai, *, user_id, ai_mode, requirement_id, plugin_proposal_id,
  correlation_id, spec, settings, now) -> PluginPackage` (`GenerationRefused` / `GenerationFailed`).
- `build_package(spec, files, provenance)` (server-built manifest; only plugin.py,
  tests/test_plugin.py, README.md accepted), `package_bundle`, `spec_sha256`.

### D. `app/builder/static_validation.py`
- `validate_package(package, spec, *, settings, builtin_ids, bundle_bytes, stored_manifest,
  workflow_check) -> StaticReport` (pure, never raises, never executes; `executable_tests` is
  always `blocked`; `workflow_compile` never passes); `verify_report`, `report_matches`.

### E. `app/builder/lifecycle.py`
- `register_builder_approvals()` (`builder.workflow` ExecutorSpec on the existing gate);
  `submit_workflow(db, gate, proposal, *, requested_by, client, settings, builder)`;
  `plugin_stage(row, version_row, *, sandbox_available)` (derived, never trusted);
  `register_plugin_draft(db, proposal, *, actor, actor_user_id, client, settings, is_admin,
  verify_report)`; `sandbox_status(app_state, settings)`.

### F. `app/builder/ai.py`
- `BuilderAi(gateway, *, settings, core_settings, paused)`, `BuilderAi.from_app_state(state)`:
  `block()` (order: request off → builder AI disabled → `claude` paused → not configured →
  budget → daily limit), `call_json(...)`, `record_block(...)` (a needed call that was not made).
- `usage_for_requirement(db, requirement_id, *, correlation_id)`, `execution_usage(db, run_ids)`.

### Integration: `app/builder/service.py`, `app/api/v1/builder.py`
Ownership (404), idempotency (`builder.write_requests`), AI only for `mode=ai` designs and
generation and only when the resolution says AI is needed (`ai_not_needed` otherwise), static
validation re-run on the stored bytes before registration, creation vs execution usage.
