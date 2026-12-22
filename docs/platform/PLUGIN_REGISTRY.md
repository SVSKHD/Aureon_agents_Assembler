# Plugin registry (Phase 2)

Source of truth: migration `alembic/versions/20261223_0041_plugin_registry.py` (schema),
`app/plugins/catalogue.py` (code → specs), `app/plugins/registry.py` (data → lifecycle,
eligibility), `app/plugins/discovery.py` (search), `app/plugins/metrics.py` (usage). The
contract a version satisfies is in [PLUGIN_CONTRACT.md](PLUGIN_CONTRACT.md); how one executes is
in [EXECUTION_CONTRACT.md](EXECUTION_CONTRACT.md).

Short refs: `contract.py`, `catalogue.py`, `registry.py`, `discovery.py`, `executor.py`, `metrics.py`, `workflows.py` are under `app/plugins/`; `plugins.py` is `app/api/v1/plugins.py`; `task_store.py`, `task_runner.py` under `app/orchestrator/`; `config.py` is `app/core/config.py`; `0041:` = the migration file above. Line numbers verified at a205c51.

Two halves, never confused (catalogue.py:4-11): the **catalogue** is code (`PluginSpec`s with
handlers, imported only from fixed in-repo modules, catalogue.py:39-58); the **registry** is data
(`plugins.plugin_versions` rows). Execution needs both and refuses when the in-process spec's
checksum differs from the registered row (executor.py:436-441).

## 1. Tables (schema `plugins`, migration 0041)

### `plugins.plugins` — one row per plugin id (0041:100-125)

| Column / object | Rule |
|---|---|
| `id` | `varchar(100)` PK |
| `name`, `description`, `category`, `capabilities[]`, `tags[]`, `author`, `creation_method` | NOT NULL (`tags` default `{}`) |
| `created_at`, `updated_at` | `now()` |
| CHECK `category` | 8 categories (0041:35-37, :116) |
| CHECK `creation_method` | `builtin`, `imported`, `ai_generated` (:117-120) |
| `ix_plugins_capabilities` | GIN on `capabilities` (:123-125) |

Identity columns are mutable: they follow the highest registered version (`_refresh_identity`,
registry.py:228-248).

### `plugins.plugin_versions` — immutable versions (0041:126-194)

| Column / object | Rule |
|---|---|
| `id` | bigint identity PK |
| `plugin_id` | FK → `plugins.plugins.id` ON DELETE RESTRICT (:129-134) |
| `version` `varchar(32)`, `checksum` `varchar(64)` | UNIQUE `uq_plugin_versions_plugin_version (plugin_id, version)` (:177); CHECK `length(checksum)=64` (:179) |
| `input_schema`, `output_schema`, `config_schema`, `limits`, `dependencies` | JSONB |
| `determinism`, `side_effect`, `execution_mode`, `trust`, `ai_usage` | CHECKs (:180-191) |
| `timeout_seconds` | CHECK `BETWEEN 1 AND 900` (:192) |
| `permissions[]`, `secret_refs[]`, `test_refs[]` | text arrays, default `{}` |
| `lifecycle` | default `draft`, CHECK 7 states (:165, :178) |
| `lifecycle_changed_at/_by/_reason`, `test_evidence` (JSONB `{}`) | the only mutable state |
| `ix_plugin_versions_lifecycle` | (:195) |

**Immutability trigger** `plugins.forbid_version_mutation()` / `plugin_versions_immutable`
(0041:46-71), BEFORE UPDATE OR DELETE:
- any DELETE → `restrict_violation` (:50-53);
- any change to the 26 `IMMUTABLE_COLS` (identity, checksum, schemas, every declared behaviour
  and security field, provenance, `created_at`; :39-44) → `restrict_violation` (:54-59);
- `lifecycle` leaving `revoked` → `restrict_violation` (:60-63).

`test_refs`, `test_evidence` and the `lifecycle*` columns are deliberately not in the list.
Evidence: `tests/test_plugins_registry_db.py:93` (`test_versions_are_immutable_in_the_database`).

### `plugins.executions` — one row per execution attempt (0041:198-257)

| Column / object | Rule |
|---|---|
| `id` | UUID PK (= `ExecutionRequest.execution_id`) |
| `correlation_id` | UUID NOT NULL |
| `run_id` | FK → `orch.tasks.id` ON DELETE SET NULL (:204) |
| `workflow_id`, `workflow_version`, `step_id`, `user_id` | nullable, **no FK** |
| `(plugin_id, plugin_version)` | FK `fk_plugin_executions_version` → `plugin_versions(plugin_id, version)` ON DELETE RESTRICT (:242-247): history survives revoke |
| `idempotency_key` | UNIQUE `uq_plugin_executions_idempotency_key` (:241) |
| `status` | default `running`; CHECK `running, succeeded, failed, timed_out, refused` (:237-240) |
| `input_digest` NOT NULL; `input_refs`, `input_preview`, `config`, `side_effects`, `resource` JSONB; `output`, `output_digest`, `output_bytes`, `artifact_refs[]` | see EXECUTION_CONTRACT §2 |
| `error_class`, `error_code`, `error_message` (≤300), `retry_eligible`, `python_only`, `ai_calls` | |
| Indexes | `(correlation_id)`, `(run_id)`, `(plugin_id, started_at)`, `(workflow_id, workflow_version)` (:250-257) |

## 2. Catalogue loading and startup sync

| Step | Behaviour | Where |
|---|---|---|
| Load | `app.plugins.library.builtin_plugins()` + `app.plugins.adapters.future.future_contracts()`; a missing module is skipped, nothing else | catalogue.py:39-58 |
| Index | duplicate `(id, version)` → `DuplicatePluginVersion` | catalogue.py:61-71 |
| Callers | API lifespan (`app/main.py:79`, `where="api"`) and orchestrator worker before its first pass (`app/workers/orchestrator.py:121`) | |
| Switch | `PLUGINS_SYNC_ON_STARTUP` (default `True`, `app/core/config.py:517`); false = return immediately | catalogue.py:105-106 |
| Cap | whole sync under `asyncio.wait_for(..., 15.0)` (`STARTUP_SYNC_TIMEOUT_SECONDS`) | catalogue.py:32, :127 |
| Never fatal | `VersionConflict` logged (`plugin_version_conflict`) and the rest committed; any other exception logged by class name only | catalogue.py:114-117, :128-129 |
| Idempotent | `INSERT … ON CONFLICT DO NOTHING` on `plugins` (`id`) and on `plugin_versions` (`uq_plugin_versions_plugin_version`) | registry.py:164-187 |
| Checksum | no insert → compare stored checksum: equal = `unchanged`; different = `conflicts` + audit `plugin_version_conflict`; stored row never touched | registry.py:188-206 |
| Refusal | after every spec is processed, `VersionConflict(report)` if any conflict | registry.py:223-224 |

Evidence: `tests/test_plugins_registry_db.py:33` (idempotent), `:51` (concurrent registration
writes one row per version), `:73` (changed code under a published version is refused);
`tests/test_plugins_catalogue_db.py:57` (second sync inserts nothing).

A conflicting plugin stays registered with its *old* checksum, so the executor refuses it
(`checksum_mismatch`) until the version is bumped.

## 3. Initial lifecycle on registration

`version_row_values` (registry.py:97-144): `active` with `test_evidence =
{"kind": "declared_test_refs", "test_refs": [...]}` iff `is_builtin_executable(spec)`
(registry.py:88-94: `trust=builtin` ∧ `creation_method=builtin` ∧ `execution_mode=inproc` ∧ a
handler); otherwise `draft` with empty evidence. Audit `plugin_lifecycle_<state>` with
`reason: registration` (registry.py:208-222).

| Group (SHARED_CAPABILITY_CATALOG.md) | Count | Initial state | Why |
|---|---|---|---|
| In-process built-ins | 41 | `active` | reviewed repo code with a handler and declared test refs |
| `orch.freefall.*` (ACTIONS described as plugins, `execution_mode=worker`, no handler) | 3 | `draft` | not executable by the in-process executor |
| Future contracts (`net.fetch`, `net.browser.render`, `html.extract`, `gmail.search`, `gmail.draft`) | 5 | `draft` | describe-only Phase 3 contracts |

Evidence: `tests/test_plugins_catalogue_db.py:57`, `tests/test_plugins_registry_db.py:107`.

## 4. Lifecycle transitions

`registry.transition` (registry.py:263-312), exposed as `POST
/api/v1/plugins/{id}/versions/{v}/lifecycle` (admin + CSRF, `app/api/v1/plugins.py:306-337`).

| Rule | Where |
|---|---|
| Legal moves = `LIFECYCLE_MOVES` (draft→validated/revoked; validated→approved/draft/revoked; approved→active/revoked; active→disabled/deprecated/revoked; disabled→active/deprecated/revoked; deprecated→active/disabled/revoked) | contract.py:105-113 |
| Row locked `FOR UPDATE` | registry.py:277-282 |
| `revoked` → anything: `revoked_terminal` (409); also the DB trigger | registry.py:286-287 |
| Illegal move: `illegal_lifecycle_move` (409) | registry.py:288-289 |
| → `active` needs non-empty `test_evidence` (stored or passed): `no_test_evidence` (409) | registry.py:290-291 |
| Audit event `plugin_lifecycle_<to>` with from/to/reason/actor | registry.py:299-311 |

The API body is `{to, reason}` only (`app/schemas/plugins.py:168-172`): it cannot supply test
evidence, so in Phase 2 a `draft` can reach `approved` but never `active` through the API.
Re-activating a built-in (disabled→active) works because its evidence is stored.
Evidence: `tests/test_plugins_registry_db.py:120`, `:155`.

## 5. Eligibility (`check_eligible`, registry.py:318-344)

Returns every reason a version may not execute now ([] = eligible):

| Reason | Condition | Line |
|---|---|---|
| `lifecycle_<state>` | not in `EXECUTABLE_STATES` = {active, deprecated} (contract.py:114) | :330-331 |
| `execution_mode_unavailable` | `execution_mode != inproc` | :332-333 |
| `permission_denied` | declared permissions ⊄ caller scopes | :334-335 |
| `approval_required` | `approval_required` and not approved — Phase 2 has no plugin approval flow, callers never pass `approved=True`, so it always refuses | :336-337 |
| `untrusted` / `trust_not_builtin` | trust ≠ builtin | :338-341 |
| `creation_method_not_builtin` | creation ≠ builtin | :342-343 |

Applied twice: at task/run creation (`task_store._prepare_plugin_step`, task_store.py:138-144;
`permission_denied` alone → 403 `scope_not_allowed`, else 422 `plugin_not_eligible`) and again at
execution (executor.py:426-433). Workflow versions additionally require `lifecycle == active`
and no `approval_required` at publish time (workflows.py:105-110). A `deprecated` version runs
with `warning: plugin_version_deprecated` on its `plugin_execution_started` event
(task_runner.py:258-259; `tests/test_plugins_orch_db.py:483`).

## 6. Version resolution

Exact pin only. `parse_ref("<id>@<MAJOR.MINOR.PATCH>")` refuses ranges and `latest`
(registry.py:361-366); orch plugin steps are `plugin:<id>@<x.y.z>` (task_store.py:47-50, :132);
the executor looks up exactly `(plugin_id, plugin_version)` (executor.py:395-400).
`latest_active` exists for display only (registry.py:355-358).
Evidence: `tests/test_plugins_runtime_unit.py:91`, `:97`.

## 7. Discovery (deterministic; discovery.py)

No LLM, no embeddings (discovery.py:1-4). `GET /api/v1/plugins/discover`
(`app/api/v1/plugins.py:123-194`).

| Stage | Rule | Line |
|---|---|---|
| Candidates | every `plugin_versions` row joined to `plugins` | :248-271 |
| Lifecycle | default executable states; `include_inactive=true` = all 7 | :72; plugins.py:160-164 |
| Filters | category, side_effect, determinism (equality); permissions: candidate ⊆ caller scopes (default: the caller's role scopes, plugins.py:154-156) | :191-200 |
| Capability | exact tag, or prefix on a dot boundary (`text` matches `text.normalize`, not `textual`) | :181-185, :201-205 |
| Schema (`accepts_schema_of=<id@ver>`, the producer's output schema) | every **required** consumer input must exist in producer output properties with a compatible type, else excluded | :151-165 |
| Types | from `type`, `anyOf`/`oneOf` union, `const`/`enum`, local `$ref` into `$defs`; consumer `number` accepts `integer`; unconstrained consumer accepts anything; untyped producer satisfies only unconstrained; arrays also compare `items`; producer `null` must be accepted | :82-148 |
| Score | 2 × matched required + 1 × matched optional; score 0 → excluded | :160-175 |
| Order | `(not exact_capability, -score, -reuse)` then `(plugin_id, semver desc)` (two stable sorts) | :214-215 |
| Reuse | `COUNT(DISTINCT correlation_id)` of executions with `status <> 'refused'` per version, **scoped to the caller's own rows** (`user_id=None` only for admins) | :227-245; plugins.py:170-173 |

Evidence: `tests/test_plugins_runtime_unit.py:208`, `:214`, `:239`, `:261`;
`tests/test_plugins_registry_db.py:181`.

## 8. Usage and reuse metrics (SQL equivalents of `app/plugins/metrics.py`)

Computed only from durable rows; no in-memory counters (metrics.py:1-3). Owner scope adds
`AND e.user_id = :me` (metrics.py:49-61).

```sql
-- totals (metrics.totals): `ran` = finished executions, status NOT IN ('refused','running')
SELECT e.status, count(*),
       count(*) FILTER (WHERE e.status NOT IN ('refused','running') AND NOT EXISTS
         (SELECT 1 FROM ai.usage u WHERE u.execution_id = e.id))          AS python_only,
       count(*) FILTER (WHERE e.status NOT IN ('refused','running') AND EXISTS
         (SELECT 1 FROM ai.usage u WHERE u.execution_id = e.id))          AS ai_assisted
FROM plugins.executions e GROUP BY e.status;

-- per version (metrics.per_plugin, :140-191)
SELECT e.plugin_id, e.plugin_version,
       count(*) FILTER (WHERE e.status <> 'refused')                      AS executions,
       count(*) FILTER (WHERE e.status = 'succeeded')                     AS succeeded,
       count(*) FILTER (WHERE e.status IN ('failed','timed_out'))         AS failed,
       count(DISTINCT e.correlation_id) FILTER (WHERE e.status <> 'refused') AS distinct_runs,
       count(DISTINCT e.workflow_id)    FILTER (WHERE e.status <> 'refused') AS distinct_workflows,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY e.duration_ms) FILTER (WHERE e.status <> 'refused'),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY e.duration_ms) FILTER (WHERE e.status <> 'refused'),
       v.replaces_ai_purpose
FROM plugins.executions e
JOIN plugins.plugin_versions v ON v.plugin_id = e.plugin_id AND v.version = e.plugin_version
GROUP BY e.plugin_id, e.plugin_version, v.replaces_ai_purpose;
```
`success_rate = succeeded / executions` (:185). Served by `GET /api/v1/plugins/usage`
(plugins.py:197-209) and `GET /api/v1/observatory/analytics`. Python-only/AI-assisted are read
from `ai.usage` via `EXISTS` at query time, not from the `python_only`/`ai_calls` snapshot
columns (metrics.py:8-11, :81-85).

## 9. Retention and grants

| Item | Rule | Where |
|---|---|---|
| `purge_old_executions(db, now, retention_days=None)` (None → `PLUGINS_EXECUTION_RETENTION_DAYS`, default 180) | deletes rows with `status <> 'running'`, `finished_at < now − days`, and `run_id IS NULL` or the run is `succeeded/failed/cancelled`; caller commits | executor.py:928-948 |
| Scheduling | **not** wired into the scheduler `TASKS` in Phase 2; the retention comes from `PLUGINS_EXECUTION_RETENTION_DAYS` (config.py:525, 7–3650 days) | app/plugins/executor.py `purge_old_executions` |
| Registry tables | never deleted from (trigger + no DELETE grant) | |
| 0041 grants | roles with `trading` usage: writers (INSERT on `trading.trading_signals`) get SELECT/INSERT/UPDATE on all `plugins` tables + DELETE on `plugins.executions` only + sequences; readers get SELECT | 0041:73-95 |
| `deploy/sql/roles.sql` | `plugins` is a DML schema for the app role (roles.sql:164-165, :212-220), then §4b revokes DELETE on every `plugins` table (and in default privileges) and re-grants DELETE on `plugins.executions` | roles.sql:224-245 |

Evidence: `tests/test_plugins_executor_db.py:310`; purge as the app role `tests/test_db_roles.py:383`.

## 10. Integration with existing registries

| Existing | Phase 2 relation | Where |
|---|---|---|
| `ActionSpec` / `ACTIONS` (`app/orchestrator/actions.py:55`) | **Described** as `orch.<action>` plugins (`execution_mode=worker`, no handler, copied input model/idempotency/approval/scopes); registered `draft`; the orch worker keeps running them unchanged | app/plugins/adapters/orch_actions.py:1-12, :50-82 |
| orch engine (`orch.tasks/task_steps/task_events`, worker `run_once`) | **Runs** plugin steps (`agent_id="plugins"`); workflow runs are ordinary orch tasks; no second scheduler or queue | workflows.py:1-8; task_runner.py:81-92 |
| Approval engine (`audit.approval_*`) | unchanged for orch action steps (task_store.py:685-710); approval-required plugins are refused in Phase 2 (§5) | |
| Audit (`app/services/audit`) | `plugin_lifecycle_*`, `plugin_version_conflict`, `workflow_version_created`, `workflow_run_started` | registry.py:199-222, :299; app/api/v1/workflows.py:182, :249 |
| `ai.usage` | attribution columns (0043) — see [AI_INVOCATION_ATTRIBUTION.md](AI_INVOCATION_ATTRIBUTION.md) | |
| `ai.artifacts` | `side_effect=artifact` outputs persisted as owned artifacts | executor.py:291-343 |

Stay independent (not plugins):

| Registry | Why |
|---|---|
| Agent registry `app/agents/registry.py` (`agents.agents`, runs, heartbeats) | it records *which processes run* and their health, best-effort (`app/agents/registry.py:1-7`); plugins are capabilities those processes call (PLUGIN_CONTRACT.md intro) |
| Scheduler `TASKS` (`app/workers/scheduler.py:557`) | time triggers for jobs, not typed capabilities with schemas. Turning a schedule into a workflow trigger is PROPOSED (08 decision D1) |
| AI tool registry (`app/ai/tools/__init__.py:10`, `app/ai/tools/registry.py`) | tools are exposed to a model inside a chat turn; plugins are executed by Python with zero model calls. Merging them is a Phase 3+ decision (PROPOSED) |
