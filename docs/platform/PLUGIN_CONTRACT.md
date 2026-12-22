# Plugin contract (Phase 2)

Source of truth: `app/plugins/contract.py`. A plugin is an evolved `ActionSpec`
(`app/orchestrator/actions.py`): the same "typed input model + handler + declared safety" idea,
extended with versioning, lifecycle, provenance and an execution contract. There is no second
agent registry: agents stay in `app/agents/registry.py`; plugins are the reusable *capabilities*
agents and workflows call.

## 1. Identity

| Field | Rule | Where |
|---|---|---|
| `plugin_id` | dotted lower-case, 2–5 parts (`data.csv.parse`) | `PLUGIN_ID_RE`, contract.py:35 |
| `version` | strict semver `MAJOR.MINOR.PATCH`, no ranges | `SEMVER_RE`, contract.py:36 |
| `name`, `description` | 1–120 / 1–2000 chars | `contract_problems`, contract.py:217 |
| `category` | ingestion, transformation, analysis, text, reporting, research, integration, control | `Category`, contract.py:41 |
| `capabilities` | ≥1 dotted tag (`table.parse.csv`); closed vocabulary in `app/plugins/library/types.py` | `CAPABILITY_RE`, contract.py:37 |
| `author`, timestamps | `Provenance.author`; `created_at` on `plugins.plugins` / `plugins.plugin_versions` | models/plugins.py |

## 2. Execution declaration

| Field | Meaning |
|---|---|
| `input_model`, `output_model`, `config_model` | pydantic models with `extra="forbid"` (refused otherwise). Their JSON schemas are stored per version and served by the API. |
| `handler` | a plain sync function `(ctx: PluginContext, inputs, config) -> output` (`Handler`, contract.py:162; called at executor.py:364). Only for `creation_method=builtin`. |
| `limits` (`ResourceLimits`) | `timeout_seconds` 1–900 (orch steps additionally cap at lease − 15 = 105 s), `max_input_bytes`, `max_output_bytes`, `memory_mb`, `cpu_seconds` |
| `determinism` | `deterministic` = same input+config → same output, no clock/network/AI. Deterministic ⇒ `ai_usage="none"`. |
| `idempotent`, `retry_eligible` | retry-eligible ⇒ idempotent |
| `side_effect` | none, artifact, internal_write, external_write. Any write ⇒ `approval_required`. |
| `execution_mode` | `inproc` (trusted built-in, Phase 2), `worker` (an existing domain worker / orch action), `sandbox` (Phase 3; never executable in Phase 2) |
| `ai_usage`, `replaces_ai_purpose` | `none`/`optional`/`required`; the AI purpose this plugin makes unnecessary (feeds the *estimated* avoided-calls metric) |

## 3. Security declaration (`Security`)

`permissions` (orch scopes, `app/orchestrator/scopes.py`), `network` (none / allowlist — Phase 3
egress proxy), `filesystem` (none / scratch / read_data_root), `secret_refs` (env-var *names* only,
`SECRET_REF_RE`; never values), `approval_required`, `trust` (builtin / reviewed / untrusted).
Validation status is the lifecycle plus `test_evidence` on the version row.

## 4. Lifecycle

```
draft → validated → approved → active ⇄ disabled
              ↘ draft          active ⇄ deprecated ⇄ disabled
any state → revoked (terminal)
```
`LIFECYCLE_MOVES`, contract.py:105. Executable states: `active`, `deprecated`
(`EXECUTABLE_STATES`). The database enforces the terminal state too: the trigger
`plugins.forbid_version_mutation()` (migration 0041) refuses un-revoking, any change to an
immutable column, and any DELETE of a version row.

## 5. Provenance and immutability

`Provenance(creation_method, author, source_ref, dependencies, test_refs, wraps)`.
`source_checksum(spec)` (contract.py:249) = sha256 over the handler source, the three schemas and
every declared field. A published `(plugin_id, version)` is immutable: re-registering the same
version with a different checksum is refused (registry `VersionConflict`), never overwritten.
Execution always names an exact version (`ExecutionRequest.plugin_version`); nothing resolves
"latest" implicitly, so there is no silent upgrade. Compatible workflow versions are derived from
`orch.workflow_versions` definitions that pin the version.

Known limit (PROPOSED for Phase 3): the checksum covers the handler function's own source, not
helpers it calls in other modules (`app/plugins/library/common.py`). A helper change is caught by
the per-plugin determinism/golden tests listed in `test_refs`, not by the checksum. Phase 3 should
hash the handler's module closure and require a version bump on any change.

## 6. Creation methods

| Method | Phase 2 rule (`contract_problems`, contract.py:233) |
|---|---|
| `builtin` | code in this repo, reviewed by PR; may be `inproc` with a handler |
| `imported` | must be `execution_mode=sandbox` and carry **no handler** → cannot execute in Phase 2 |
| `ai_generated` | same as imported. Generated Python is never imported or executed in Phase 2. |

## 7. Validation

`PluginSpec.__post_init__` raises when `contract_problems(spec)` is non-empty, so an invalid spec
cannot even be constructed. Every built-in's `test_refs` resolve to real test functions
(`tests/test_plugins_library_unit.py`).

See also: [EXECUTION_CONTRACT.md](EXECUTION_CONTRACT.md), [PLUGIN_REGISTRY.md](PLUGIN_REGISTRY.md),
[SHARED_CAPABILITY_CATALOG.md](SHARED_CAPABILITY_CATALOG.md).
