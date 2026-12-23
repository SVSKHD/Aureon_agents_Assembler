# Phase 3 workstreams D+E: execution policy, plugin lifecycle, approvals

Branch `p3/policy` (based on `feat/phase3-runtime` 76b94db plus the cherry-picked lead fix
"Phase 3 foundation: drop the sandbox_artifact CHECK"). Nothing is pushed, deployed or
applied to production. No untrusted plugin was activated, and neither were the 8 Phase 2
drafts.

## What was built

### 1. Unified execution policy (`app/runtime/policy.py`)

`resolve_policy(row, permission, *, settings, approved, python_only, available_isolation,
granted_secrets, integrity_ok, stop_target_in_scope, stage, worker_available)` returns a
`PolicyDecision`: either an `ExecutionPolicy` or refusal codes, sorted in the fixed
`REFUSAL_ORDER`. It covers:

- lifecycle (`plugin_revoked`, `lifecycle_<state>`);
- execution mode and trust (`execution_mode_unavailable`, `sandbox_required`; untrusted or
  reviewed code is never run in-process or downgraded);
- scopes and owner (`permission_denied`: write and stop effects need an owning user);
- approvals (`approval_required`: step approval, plus an approval for every non-builtin
  version);
- python-only runs (`python_only_ai_plugin`);
- isolation (`isolation_unavailable`, `isolation_insufficient`);
- artifact and integrity (`artifact_missing`, `integrity_mismatch`: unverified counts as a
  mismatch at execute time);
- network (`network_unavailable`: no egress proxy exists yet);
- filesystem (`filesystem_denied`);
- secrets (`secret_not_granted`: only names granted by the version's own executed
  approval, and never in-process);
- stop scope (`stop_target_out_of_scope`);
- unknown values (`policy_unknown_value` for any unknown enum, limit key, extra key or
  malformed value).

Limits are clamped down to the platform maximum and never raised.

New `ExecutionPolicy` fields, all defaulted so A's executor stays compatible:

- `retry_eligible` (False for `stop` and for non-idempotent plugins);
- `stop_scope_required`;
- `artifact_sha256`;
- `closure_checksum`.

`stage="compile"` defers the two checks that need the concrete dispatch: the stop target
and the sandbox artifact re-hash. `worker_available=True` lets the orchestrator worker
dispatch built-in `worker`-mode actions (Freefall). Everywhere else they stay
`execution_mode_unavailable`, as in Phase 2.

`registry.check_eligible` is now a thin wrapper over `resolve_policy`. It keeps the Phase 2
codes and their order (`untrusted`, `trust_not_builtin`, `creation_method_not_builtin`)
and appends Phase 3 codes after them. Phase 2 test doubles with only some fields get safe
defaults.

### 2. Freefall cancellation as a scoped stop (P2-D5)

`orch.freefall.task.cancel@1.1.0` declares `side_effect=stop`. Its wrapper contract is
unchanged: same input, scopes, idempotency, and no approval. Version 1.0.0 stays immutable,
and `1.1.0` registers as a draft, like the other worker-mode wrappers.

`registry.authorize_stop_target(db, owner_user_id, target_task_id, run_id)` decides scope:

- Inside a run, only a task that run submitted counts: a succeeded `freefall.task.submit`
  step whose output names it, or a `committed`/`reconciled_done` ledger entry of the run.
  An `uncertain` ledger entry does not count.
- Outside a run, the same owner's submissions count: any orch task of theirs, or the
  `freefall_task_submitted` audit event from the admin API.

Anything else is `out_of_scope`. The check is read-only.

### 3. Bounded regex (P2-D3)

The new engine is `app/plugins/library/regex_engine.py`, on **RE2** (google-re2
1.1.20261208).

- Matching is linear-time.
- Compiled programs are capped at 8 MiB, and inline flags are supported.
- Error codes are `unsupported_regex`, `bad_regex` (the pattern text is never echoed) and
  `regex_engine_unavailable`.
- There is never a fallback to a backtracking engine.

Version 1.1.0 of `text.regex.match`, `text.extract.fields`, `data.table.filter` and
`data.table.validate` (`app/plugins/library/bounded.py`) keeps the same schemas and gives
the same output on the Phase 2 samples. Patterns that 1.0.0 refused as `unsafe_regex` now
run in linear time.

**Why RE2 over `regex` + timeouts:** `regex` still backtracks. A timeout bounds the damage
but turns results into a function of machine load: the same input can match on an idle
host and time out on a busy one, which breaks determinism and makes retries
unpredictable. RE2 guarantees time linear in the input by construction. Its cost is no
backreferences and no lookaround, and those patterns are refused explicitly. The wheel
(cp312 manylinux_2_27/2_28) is 602 KB and 1.6 MB installed.

**Why 1.0.0 is kept:** published versions are immutable, and production workflow versions
pin `data.table.filter@1.0.0` (`app/plugins/demos.py`). Removing that code path would
break them. The 1.0.0 handler modules are byte-identical. The 1.1.0 handlers live in a
separate module and reuse their private helpers.

### 4. Python-only enforcement

`check_model_call_allowed(label)` is the first statement of each model entry point:

- `ClaudeGateway.call`;
- `HttpTextProvider.stream` (OpenAI, Gemini);
- `ClaudeCLI.run`;
- every Anthropic SDK message endpoint (`Messages`/`AsyncMessages` `create` and `stream`),
  wrapped when `app/ai/gateway.py` is imported, idempotently, keeping the original calling
  convention and `__wrapped__`.

`app/aureon/*` and the budget code are untouched.

### 5. Plugin lifecycle through the existing ApprovalGate

The new ApprovalGate kind is `plugin.version` (`registry.register_plugin_approvals()`,
registered when `app/api/v1/plugins.py` is imported). The approver sees three artifacts:

- `version`: the immutable definition, including the closure/artifact sha and the requested
  secret names;
- `evidence`: the validation evidence and its digest;
- `artifact`: the declared and the recomputed sha256.

Any drift before execution invalidates the request through the gate's own drift check.
`on_status` returns the version to `validated` when the request is denied, expires, is
invalidated or fails.

Gates in `registry.transition` (every path goes through it):

- **draft → validated:** passing evidence bound to the version, artifact and checksum, with
  a content digest.
- **→ pending_approval:** a filed request.
- **→ approved:** only the executed `plugin.version` request. The generic lifecycle
  endpoint cannot approve.
- **→ active (non-builtin):** all of `activation_problems`: evidence, the executed request
  with quorum reached, evidence digest and artifact sha matching the approval, and the
  stored artifact re-hashing.

Revoked is terminal. New executions are refused with `plugin_revoked`.

**Engine contract for revocation** (`registry.revocation_status(db, refs)` →
`RevocationStatus.running_action(isolation)`):

| Category and isolation | Running execution |
|---|---|
| `security`, sandboxed | `cancel_at_heartbeat`: `Hooks.cancelled` kills the container |
| Anything else | `finish_flagged`: the execution gets `policy_violations += ["plugin_revoked"]` |

In every case, dependents of a step whose plugin was revoked before it finished are
skipped (`upstream_revoked`). `revoke()` writes a `plugin_revoked` OrchEvent for each
running execution that belongs to a run, plus an audit event.

### 6. Validation pipeline (`app/plugins/validation.py`)

**Bundle format** `aureon.bundle.v1`, aligned with workstream A's supervisor: a
deterministic zip. Members are stored uncompressed, sorted, with fixed timestamps and modes:

- the source files;
- `aureon_bundle.json` (the format and the manifest);
- `requirements.lock`, when present.

`artifact_sha256 = sha256(zip)`, so the hash covers every file, the manifest and the
lockfile. `parse_bundle` requires the canonical form. Imported versions get these values:

- `source_ref` = the manifest entrypoint;
- `sandbox_image` = `SANDBOX_IMAGE`;
- the artifacts row's `manifest.entrypoint` set.

**Checks** (all of them always run, so the evidence is complete):

1. `schema`: manifest contract rules, and agreement between the row and the manifest.
2. `dependencies`: `name==version --hash=sha256:` pins, matching the manifest and on the
   allowlist from `sandbox/requirements.lock`. If that file is absent, nothing is allowed.
3. `security`: an AST scan.
   - Refused imports: subprocess, ctypes, pickle and similar, network modules unless
     allowed, and MetaTrader5.
   - Refused calls: eval/exec/compile/`__import__`/getattr...
   - Refused access: os attributes, dunder escapes, file access outside `/tmp/` scratch, and
     the Aureon order names.
   - A parameter named `input` is allowed, because A's entrypoint signature is
     `run(input, config)`.
4. `integrity`: the artifact re-hashes, the bundle parses canonically, and the lockfile
   hash matches.
5. `tests`: the manifest's declared cases run in the sandbox through an injectable
   `SandboxRunner` (`app.state.sandbox_runner`), at the isolation the trust level
   requires.
   - No runner or weaker isolation fails the check; it never runs in-process.
   - Measured cpu/memory/wall values are recorded, unmeasured ones are null.

Built-in versions are reviewed through pull requests. Their evidence is the checksum,
closure vs lock and the declared `test_refs`.

### 7. Integrity (P2-D1, `app/plugins/closure.py`)

The closure checksum of a built-in is computed by AST import analysis, without importing
anything:

- the handler module and the transitive `app.*` imports, by file sha256;
- parent packages by their import-time code only (function bodies stripped);
- `from pkg import mod` follows only `mod`;
- third-party code pinned by distribution version;
- the stdlib pinned by Python major.minor.

The committed lock `app/plugins/catalogue.lock.json` holds 45 in-process built-ins.

- **CLI:** `python -m app.plugins.closure --check | --write | --check-distributions`.
- **Sync:** records `closure_checksum` NULL→value once, only when the code matches the lock. The recorded value is the code-only checksum; dependency drift is logged (`plugin_dependency_drift`) and fails CI `--check-distributions`, but never disables a version (lead integration change).
  A later mismatch (code differs from the lock or from the recorded value) makes the version
  non-executable (`integrity_mismatch`) and is audited as `plugin_version_conflict`. It is
  never fatal.
- **Guard:** `tests/test_policy_closure.py::test_catalogue_lock_is_current` fails when a
  closure changes without a version bump and a lock update.
- **For the compiler:** `pinned_checksums(db, refs)` re-verifies the closure (built-ins) or
  re-hashes the artifact (sandbox) now. A built-in whose closure is not recorded yet counts
  as not verified.

### 8. API (`app/api/v1/plugins.py`, admin + CSRF + `Idempotency-Key`)

Endpoints:

- `POST /api/v1/plugins/{id}/versions/{v}/validate`
- `/request-approval`
- `/activate` `{reason}`
- `/disable` `{reason}`
- `/revoke` `{reason, category: security|defect|superseded|other}`
- `POST /api/v1/plugins/imports` `{manifest, files, lockfile?, encoding: text|base64}`:
  creates a draft and executes nothing. Limits: 64 files, 256 KiB a file, 2 MiB a
  bundle. A built-in id is refused.

Every operation returns the stable `LifecycleActionOut`:

- `operation`, `plugin_id`, `version`, `lifecycle`;
- `replayed`, `created`;
- `approval_id`, `artifact_sha256`;
- `validation{passed, digest, checks[]}`;
- `running_executions`.

Idempotency is stored in `plugins.lifecycle_requests` (revision **0047**):

- A replay under the same key returns the first result with `replayed: true`.
- The same key with a different request gets a 409 `idempotency_conflict`.
- Keys are scoped per admin.

The generic `/lifecycle` endpoint still works for disable, deprecate and activate (with
all gates). `to: revoked` takes the same path as `/revoke`. Every transition is audited
(`plugin_lifecycle_<to>`, `plugin_imported`, `plugin_validation_finished`,
`plugin_approval_requested`, `plugin_approved`, `plugin_revoked`).

## Tests and results

All tests ran under `nice -n 15` against throwaway containers: Postgres 17 `p3-policy-pg`
and Redis `p3-policy-redis`. Both have been removed.

New:

| File | Covers | Result |
|---|---|---|
| tests/test_policy_resolve.py | every refusal code (a guard test asserts all were produced), ordering, unknown values (23 cases), clamping, worker mode, compile stage, `check_eligible` compatibility | 43 passed |
| tests/test_policy_regex_bounded.py | the 1.1.0 test_refs; same output as 1.0.0 on the samples; `(a+)+$` on 90k chars stays linear; unsupported/bad patterns; 1.0.0 unchanged | 20 passed |
| tests/test_policy_closure.py | the lock guard, self-consistency, determinism across processes and hash seeds, change detection on a throwaway repository, verdicts, CLI | 11 passed |
| tests/test_policy_python_only.py | gateway, SDK endpoints (sync and async, create and stream), HTTP provider, CLI, a capability calling the gateway, `create_task`, `asyncio.to_thread`, no change outside the scope | 8 passed |
| tests/test_policy_validation.py | zip bundle determinism and coverage, limits, canonical form, manifest rules, AST scan (17 rules), pipeline with a fake runner, fail-closed cases, dependencies, integrity and drift, evidence forgery | 38 passed |
| tests/test_policy_stop_scope_db.py | the stop spec contract and policy; run, owner and other-owner scope; uncertain ledger; malformed targets | 2 passed |
| tests/test_lifecycle_api_db.py | full lifecycle via ApprovalGate (self-approval refused, quorum of two other admins, activate refused while pending), immutability triggers, re-import, disable/activate/revoke, revocation contract, audit, drift invalidation, denial, the generic endpoint cannot shortcut, failed validation, no runner, 403 non-admin, CSRF, idempotency replay/conflict, built-in id import refused, `pinned_checksums` | 6 passed |

Regression run in one pass: the new tests above, all `tests/test_plugins_*`, freefall_contract,
orchestrator_registry, the ai_budget, ai_gateway, ai_providers and ai_attribution suites
(unit and db), approval_engine (unit and db), claude_review_unit, ui_manifest (unit and db),
aureon_unit and orchestrator_tasks (unit, db and api_db).

- Result: **969 passed, 2 failed**, in 13 min, with the DB recreated after the lead's 0045
  fix.
  - `test_plugins_catalogue_doc` failed because the generated catalogue needed regenerating
    for the 5 new versions. It now passes after the regeneration.
  - `test_plugins_review_api_db::test_openapi_names_are_unique_and_enums_are_typed` is a
    pre-existing failure: the `cancelled` status in `app/schemas/plugins.py` at 76b94db.
    D+E does not touch it.
- For comparison, the baseline before D+E on the same suites was 8 failed, 585 passed, 58
  errors, nearly all from the 0045 CHECK.
- The budget code is untouched, and `test_ai_budget.py` passes unchanged.
- `tests/test_migrations_rollback.py`: 9 passed. Every revision downgrades and upgrades
  again, including 0047, which was also checked by hand: upgrade, then downgrade to 0046
  drops the table, then upgrade again.
- ruff check and format (latest) are clean on app, tests and alembic. mypy strict is clean
  on app/plugins, app/runtime, app/ai, app/api/v1/plugins.py and
  app/integrations/claude_cli.py.

Existing tests changed minimally:

- `tests/test_plugins_library_unit.py`: SPECS is limited to 1.0.0, and the list of Phase 3
  bumps is explicit.
- `tests/test_plugins_registry_db.py`: draft→validated is now `validation_required`.

## Decisions

- **RE2** for the regex engine (above). There is no fallback, and `unsupported_regex` is
  explicit.
- **Regex 1.0.0 kept** for immutability (demos pin it). New workflows should pin 1.1.0.
- **Repository code in the closure, third-party by version.** The lock compares code only,
  because third-party versions are recorded per environment at sync. A later dependency
  drift is an `integrity_mismatch`, so the image build must run `--check-distributions`.
- **Shared modules are in every closure.** `contract.py` and `common.py` are part of every
  built-in's closure, so editing them requires bumping every affected built-in. This is the
  intended strictness.
- **Approval policy left to the operator.** The `BUILTIN_POLICY` default applies: one
  approval, re-auth, and self-approval only when the requester is the only admin. The
  operator sets the quorum per kind, for example `plugin.version` → 2, in
  `audit.approval_policies`.
- **Rolling back an approval skips the evidence gate.** pending_approval → validated is not
  gated by evidence, because it is a rollback. request_approval re-checks the evidence.
- **No describe-only artifacts.** The lead dropped the 0045 CHECK, so describe-only sandbox
  specs (the test kit) are registered without an artifact and refused by policy
  (`artifact_missing`).

## Limitations

- Network allowlists are always refused (no egress proxy). Secrets are granted by name but
  need A's secret broker to deliver values.
- The validation `tests` check needs `app.state.sandbox_runner` to be set by the app or the
  worker. Until then, validation of imports always fails closed.
- `sandbox/requirements.lock` does not exist yet, so any imported dependency fails
  validation. A's plugins are stdlib-only today.
- Worker-mode Freefall actions have no code closure. `pinned_checksums` reports them as
  verified, with no closure.
- The AST scan is defense in depth. The sandbox is the boundary.
- Pre-existing failure, not caused by D+E:
  `test_plugins_review_api_db.py::test_openapi_names_are_unique_and_enums_are_typed`
  expects the Phase 2 execution status enum. 0045/models added `cancelled`.

## Requests to other workstreams

**Lead:**

1. Add to `pyproject.toml` `[project] dependencies`:
   ```
   "google-re2>=1.1.20240702,<2",  # bounded regex engine (RE2, linear time), P2-D3
   ```
2. Call `registry.register_plugin_approvals()` in `app/main.py` startup and in
   `app/workers/orchestrator.py`, so approvals execute in any process.
3. Run `python -m app.plugins.closure --check --check-distributions` in CI and in the image
   build.
4. Optionally deprecate `orch.freefall.task.cancel@1.0.0` operationally.
5. Optionally truncate `plugins.lifecycle_requests` in `tests/conftest.py` `db_clean`.

**B (engine):**

1. Compile with `resolve_policy(..., stage="compile")` and `closure.pinned_checksums`, and
   refuse refs that are not verified.
2. At dispatch, for `stop_scope_required`, call `registry.authorize_stop_target(owner,
   target, run_id)` and pass `stop_target_in_scope`. Pass `worker_available=True` from the
   worker. Never retry a stop without re-checking the target.
3. Before each dispatch and at each heartbeat, call `registry.revocation_status`, and apply
   `running_action` and `dependents_refused` (`skip_reason='upstream_revoked'`).
4. Repin demos to `data.table.filter@1.1.0` in a new workflow version.
5. Record submit outputs (`{"task_id"}`) on the step, which the stop scope reads.

**A (sandbox):**

1. Publish `sandbox/requirements.lock`.
2. Call `resolve_policy` with `granted_secrets=await registry.granted_secrets(db, row)` and
   `integrity_ok` after your re-hash, rather than leaving it None.
3. Set `app.state.sandbox_runner` for validation.
4. The bundle format is described above; the zip members follow your `unpack_bundle` rules.

**F:** the new audit events listed above, the `lifecycle_requests` table, and the
`plugin_revoked` OrchEvent.
