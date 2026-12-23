# Phase 3 independent security review

Reviewed commit: `7caffee` (Merge workstream F), worktree `/home/svskhd8/work/p3-review`,
branch `p3/review`. Date: 2026-12-23. The code was treated as the source of truth; the
`PHASE_3_CONTRACTS.md` and the workstream notes were read for intent only. No application code
was changed. Every finding that is not fixed has a test marked `xfail(strict=True)` with its
finding id, so it turns red (XPASS) once it is fixed and the marker should then be dropped.

Scope: sandbox (`app/sandbox/*`, `app/workers/sandbox_launcher.py`, `sandbox/Dockerfile`,
`sandbox/seccomp.json`, compose `sandbox-launcher`, the executor's sandbox path); policy and
lifecycle (`app/runtime/policy.py`, `app/plugins/{registry,validation,closure}.py`,
`app/api/v1/plugins.py`, RE2, python-only incl. `app/ai/python_only.py`); engine
(`app/workflows/{definition,conditions,compiler}.py`,
`app/orchestrator/{graph_store,graph_runtime,side_effects}.py`); runtime API
(`app/api/v1/runtime.py`, `app/schemas/runtime.py`); retention
(`app/services/runtime_retention.py`).

## Summary

| ID | Severity | Area | Title | Test |
|---|---|---|---|---|
| SR-12 | **High** (availability, release blocker) | policy / closure | Merged `catalogue.lock.json` is stale: every built-in plugin fails closure integrity and is refused | `test_security_review_unit.py::test_sr12_merged_catalogue_lock_matches_the_built_in_code` (and the existing `test_policy_closure.py` fails) |
| SR-01 | Medium | executor | Imported output/input schema `pattern` is matched with backtracking `re` on the worker event loop (ReDoS stalls the whole orchestrator worker) | `test_security_review_unit.py::test_sr01_sandbox_output_schema_pattern_cannot_stall_the_worker` |
| SR-03 | Medium | engine / lifecycle | Revocation is recorded but never enforced: running steps continue, dependents run | `test_security_review_db.py::test_sr03_revoked_plugin_dependents_are_skipped` |
| SR-04 | Medium | engine | `foreach` child keys are truncated to 64 chars; a collision raises inside `claim_ready_steps` and stalls every graph run | `test_security_review_db.py::test_sr04_long_foreach_key_does_not_stall_the_engine` |
| SR-02 | Low/Medium | compiler | Unbounded `anyOf`/`$ref` expansion (exponential) and self-referencing `$ref` → RecursionError / 500 | `test_security_review_unit.py::test_sr02_compiler_schema_expansion_is_bounded`, `::test_sr02_compiler_self_referencing_schema_is_a_compile_error` |
| SR-05 | Low | engine / API | Owner cancel + retry re-queues an `uncertain` step, bypassing admin-only reconcile | `test_security_review_db.py::test_sr05_owner_cannot_requeue_an_uncertain_step` |
| SR-06 | Low | sandbox supervisor | Audit hook (defence in depth) is evadable: `chdir` escapes the path check, violations can be suppressed by closing fd 3, the plugin can write the supervisor's stdout via `/proc/1/fd/1` | `test_security_review_sandbox_docker.py::test_sr06_*` (3 tests) |
| SR-07 | Low | retention | Execution retention deletes executions of failed/cancelled runs that are still retryable | `test_security_review_db.py::test_sr07_retention_keeps_executions_a_retry_needs` |
| SR-08 | Low | python-only | `python_only` contextvar scope does not follow `threading.Thread` / `run_in_executor`; whisper path unguarded | `test_security_review_unit.py::test_sr08_python_only_scope_follows_threads` |
| SR-09 | Low (hardening) | deploy | `sandbox-launcher` mounts the raw Docker socket read-write | none (config review) |
| SR-11 | Low/Info | ledger | `side_effects` key truncated to 200 chars → two effects can silently "reuse" each other | `test_security_review_unit.py::test_sr11_ledger_keys_never_collide` |
| SR-10 | Info | runtime API | Internal fields (worker id, sandbox id, fence, lease owner, test evidence) shown to non-admin owners | none |
| SR-13 | Info | misc | Smaller observations (see below) | none |

No finding breaks the kernel-level sandbox boundary: network none, read-only rootfs, CapDrop ALL,
no-new-privileges, seccomp, uid 65532, cgroup limits were verified in code and by the existing
and new docker tests.

## Findings

### SR-12 (High, availability) Stale catalogue lock after the merge

* **Where:** `app/plugins/catalogue.lock.json` (last written by 34be2c8, workstream D+E) vs
  `app/plugins/contract.py` (changed by 82085e7, workstream B+C, +56 lines). The merge
  `7caffee` did not regenerate the lock.
* **What happens:** `python -m app.plugins.closure --check` reports
  `closure changed without a new version` for every built-in version (the closure of every
  built-in handler includes `app.plugins.contract`). At startup `sync_catalogue` logs
  `plugin_version_conflict ... closure differs from catalogue.lock.json` for each.
  `registry.builtin_integrity` (registry.py:224-244) returns `False` on `lock_mismatch`,
  `resolve_policy` (policy.py:336-337) adds `integrity_mismatch`, so **every built-in plugin
  is refused**. The control fails closed as designed; the defect is the release artefact.
* **Evidence:** existing `tests/test_policy_closure.py` 3 failures
  (`test_catalogue_lock_is_current`, `test_closure_verdicts_drive_integrity`,
  `test_cli_check_passes`), `tests/test_lifecycle_api_db.py::test_pinned_checksums_for_the_workflow_compiler`
  (`builtin.verified` False), and the new SR-12 test.
* **Fix:** review the `contract.py` diff and decide per the lock rules (closure.py:18-20: a
  changed closure normally needs a new plugin version plus `python -m app.plugins.closure
  --write`). Since the change is shared contract code, not plugin logic, the owner must decide
  between bumping every built-in or accepting a lock rewrite. Then make `--check` a required CI
  gate on merges, not only on workstream branches.

### SR-01 (Medium) ReDoS in schema validation on the worker loop

* **Where:** `app/plugins/executor.py:523` `_schema_errors` (jsonschema with the default
  `re`-based `pattern`/`patternProperties`/`format` checks), called synchronously at
  executor.py:651 (`_prepare_sandbox`, inputs) and :735 (`_apply_sandbox_result`, outputs) on
  the orchestrator worker's event loop.
* **Scenario:** an imported manifest declares
  `output_schema = {"type":"string","pattern":"^(a+)+$"}`; the sandboxed code returns
  `"a"*34 + "!"`. Validation backtracks exponentially (n=24: 0.88 s, doubling per char) and
  blocks the loop: heartbeats stop, leases of all other steps on that worker expire, the
  worker is effectively down. The plugin output is fully attacker-controlled once the import is
  approved, and approvers only see `schemas_sha256` (registry.py `version_definition`), not the
  pattern. RE2 (`app/runtime/regex.py`) is not used here.
* **Fix:** reject `pattern`/`patternProperties` (and regex `format`s) in imported schemas at
  validation, or plug an RE2-backed checker into the jsonschema validator; run schema
  validation in a thread with a time budget; cap the validated value size; show schemas to
  approvers.

### SR-03 (Medium) Revocation is not enforced by the engine

* **Where:** `app/plugins/registry.py:840` `running_action`, :851 `dependents_refused`,
  :864 `revocation_status`, :887 `revoke`. `grep` shows no caller outside registry.py:
  `task_runner`/graph step execution and `graph_store` never check revocation.
  `revoke()` only records the intended action in an `OrchEvent`.
* **Scenario:** a plugin version is revoked with category `security` mid-run. The running step
  keeps its lease and finishes `succeeded`; no `policy_violation` flag is set; dependent steps
  run and consume its output. The test observed `('succeeded', [], 'succeeded')`.
  (New dispatches of the revoked version are refused by the lifecycle state check in
  `resolve_policy`; the gap is in-flight steps and already-produced output.)
* **Fix:** call `revocation_status` at dispatch and on each heartbeat; on `security`/`sandbox`
  categories set the step's cancellation hook (`Hooks.cancelled`) and kill the sandbox; flag
  `policy_violations`; mark dependents `skipped` with `upstream_revoked` when
  `dependents_refused()`.

### SR-04 (Medium) `foreach` key truncation poisons the claim loop

* **Where:** `app/orchestrator/graph_store.py:603`
  `step_key=f"{step.step_key}[{i}]"[:64]`; `claim_ready_steps` (graph_store.py:994) expands
  foreach for all candidate tasks in one transaction; `workers/orchestrator.py:134`
  `graph_pass`.
* **Scenario:** a published definition has a foreach step whose key is 62-64 characters (the
  definition allows 64). Children truncate to the same key (a 64-char key gives child `[0]` ==
  parent key), the insert violates `uq_orch_task_steps_key`, and the exception escapes
  `claim_ready_steps`. Because the poison run stays the first candidate, every `graph_pass`
  raises and **no graph run on the instance makes progress**. Requires an admin-published
  definition (or an AI-drafted one an admin publishes without noticing the key length).
* **Fix:** in `definition.py`, limit keys of steps with `foreach` to `64 - len("[9999]")`, or
  store the index in its own column; isolate each task's expansion in a savepoint and fail
  that run (`expansion_failed`) instead of aborting the pass.

### SR-02 (Low/Medium) Compiler schema expansion is unbounded

* **Where:** `app/workflows/compiler.py:122` `_resolve`, :136 `_branches`, :167
  `schema_types`, :188 `schema_at`.
* **Scenario:** a definition or plugin schema with a chain of nested `anyOf` (26 levels of 2
  branches) makes publish take minutes of CPU in the API process; a self-referencing `$ref`
  raises `RecursionError` → HTTP 500 instead of a compile error. Reachable by an admin
  publishing (`POST /workflows/{id}/versions`) and by imported plugin schemas referenced in a
  definition.
* **Fix:** memoise resolution and cap expanded nodes (e.g. 10 000) and depth; detect `$ref`
  cycles; catch `RecursionError` and report `CompileError("schema_too_complex")`.

### SR-05 (Low) Owner retry re-queues an uncertain step

* **Where:** `graph_store.py:1661` `retry_run`, `retryable = {"failed", "uncertain",
  "cancelled"}` (:1679); reconcile is admin-only (`app/api/v1/runtime.py:612-633`).
* **Scenario:** a non-idempotent step times out → `uncertain` (side effect may have happened).
  The non-admin owner cancels the run and calls `POST /runs/{id}/retry`; the step returns to
  `pending` and runs again without the admin reconcile decision the contract requires.
  Mitigated for steps with ledger rows (`ledger_begin_for_step` blocks on an uncertain row);
  steps without a ledger row are re-executed.
* **Fix:** exclude `uncertain` from `retryable` unless reconciled (`decision=retry`), or require
  admin for runs that contain uncertain steps.

### SR-06 (Low) Supervisor audit hook is evadable (defence in depth only)

* **Where:** `app/sandbox/supervisor.py:322` `make_audit_hook` (`resolve()` joins relative
  paths against the fixed `cwd` at :336; `os.chdir` is not checked), :388 `_send` ignores
  `OSError` (:396); the plugin child runs with the same uid (65532) as PID 1.
* **Scenarios (all reproduced in the real image `aureon-sandbox:dev`):**
  1. `os.chdir("/etc"); open("passwd")` and `os.chdir("/proc/1"); open("environ")` succeed
     with no violation reported (885 and 74 bytes read). The kernel boundary still holds (no
     secrets in the env, read-only rootfs), but file policy is not what the hook claims.
  2. Closing/duping fd 3 before a blocked action: the hook still blocks, but the violation is
     never delivered; the run reports `succeeded` with `violations: []`.
  3. `os.chdir("/proc/1/fd"); open("1","w")` writes into the supervisor's own result stream;
     the run ends `failed/supervisor_error`. Full forgery of the result line would need the
     supervisor to die after the injected line (theoretical); today it is a reliable way to
     corrupt results.
* **Fix:** resolve relative paths against `os.getcwd()` at event time and deny `os.chdir`
  outside the allowed roots; treat a closed/broken result pipe as a violation (the supervisor
  checks after `wait`); run the child as a different uid than the supervisor (or make PID 1
  non-dumpable) so `/proc/1/fd` is not reachable; have the launcher require exactly one
  result line carrying a per-job nonce that the child never sees.

### SR-07 (Low) Retention deletes executions a retry still needs

* **Where:** `app/services/runtime_retention.py:66` `_exec_candidates`, :133 `purge_history`;
  `graph_store.retry_run` accepts any failed/cancelled run regardless of age.
* **Scenario:** run with `a → b`; `b` fails. After the execution retention window the upstream
  execution of `a` is deleted (test: `executions_deleted=2`) while the run remains retryable;
  a retry then resolves `b`'s inputs to `ref_not_found` / conditions see `MISSING`, which can
  change which branch runs.
* **Fix:** keep executions of runs that are still retryable until the run itself is purged,
  or refuse `retry` for runs older than the execution retention.

### SR-08 (Low) python-only scope does not cross threads

* **Where:** `app/ai/python_only.py:21` (`ContextVar`), :64 `check_model_call_allowed`;
  `app/services/transcribe.py` (whisper) has no guard.
* **Scenario:** code running under `python_only_scope` that starts a `threading.Thread` (or a
  bare `loop.run_in_executor`) loses the scope, so a model call from that thread is allowed.
  `asyncio.to_thread` and tasks do propagate (verified, passing test). No current plugin,
  orchestrator or AI path was found doing this, so it is latent.
* **Fix:** document the limitation; wrap executor submissions with
  `contextvars.copy_context().run`; add `check_model_call_allowed` to the transcribe path.

### SR-09 (Low, hardening) Raw Docker socket in `sandbox-launcher`

* **Where:** `compose.yaml:458-475` mounts `/var/run/docker.sock` read-write with
  `group_add` of the socket GID. A compromise of the launcher process (it parses
  container output) is host root.
* **Fix:** put a filtering proxy in front (the repo already uses
  `tecnativa/docker-socket-proxy` for status, compose.yaml:410-427) allowing only
  containers create/start/attach/wait/kill/delete/inspect, `_ping`, `info`, `images/*/json`,
  ideally with a label filter; keep the launcher network-isolated except the internal network.

### SR-11 (Low/Info) Ledger key truncation

* **Where:** `app/orchestrator/side_effects.py:237`
  `f"orch:{task_id}:{step_key_}:{name}"[:200]`.
* **Scenario:** two effects whose names share the first ~130 characters (long step keys plus
  long effect names) map to the same key; the second is treated as a `reuse` of the first and
  silently skipped.
* **Fix:** hash the tail (`...:{sha256(name)[:32]}`) instead of truncating, or reject names
  over a limit.

### SR-10 (Info) Internal fields exposed to owners

`app/api/v1/runtime.py` / `app/schemas/runtime.py` return `worker_id`, `sandbox_id`, `fence`,
`lease_owner` and test evidence (with `strip_abs_paths`) to non-admin run owners; the graph
endpoint is not owner-scoped (consistent with the workflows API, which lists definitions to all
users). Low value to an attacker; consider admin-only projection.

### SR-13 (Info) Smaller observations

* `executor` wraps the sandbox call in `asyncio.wait_for`, but the timeout does not cancel the
  inner `HttpSandboxRunner` request task promptly; the launcher still enforces its own
  deadline and kill, so no container leaks.
* The launcher reads up to the 16 MiB body cap before taking the concurrency semaphore (only a
  bearer-token holder can do this).
* A version row with `sandbox_image = None` skips the image pin comparison (the launcher's
  single-image allowlist still applies).
* The legacy sequential `freefall.task.cancel` action path does not call
  `authorize_stop_target`; only admins hold `freefall:tasks:manage` (`USER_SCOPES =
  {"agents:read"}`), so not exploitable today.
* `app.state.sandbox_runner` is never set in the API process, so sandbox validation of imports
  always fails closed, and `approved=False` is always passed, so `approval_required` plugins
  are always refused. Both are documented and fail closed.

## Verified sound (with evidence)

| Item | Evidence |
|---|---|
| Launcher refuses any weakened container config | `app/sandbox/launcher.py` `build_container_config` + `_assert_hardened`; new test `test_launcher_refuses_any_weakened_container_config` mutates each field (network, privileged, caps, seccomp, no-new-privileges, user, readonly rootfs, binds, tmpfs exec, limits, env secrets, log driver, pid/ipc mode) and every mutation is refused |
| Container hardening in practice | existing `tests/test_sandbox_docker.py` and SR-06 tests: no network, read-only rootfs, uid 65532, limits enforced, container removed |
| Label values cannot inject | allowlisted regex; new test passes `"x; rm -rf /"` and it is refused |
| Orphan reaper scope | filters by label + name prefix + image + past deadline; never touches other containers |
| Launcher service auth | constant-time `hmac.compare_digest`, token ≥ 32 chars, 401 on missing/wrong/unprefixed token, 413 over body cap, 422 malformed, `extra=forbid` (new test `test_launcher_service_auth_and_body_cap`) |
| Secrets handling | secrets only on container stdin, `SecretStr`, excluded from wire dumps and logs |
| Supervisor framing bounded | header ≤ 32 bytes, size ≤ 24 MiB, protocol tag checked; launcher `parse_supervisor_line` bounded (new test `test_supervisor_frame_parsing_is_bounded`) |
| Bundle unpack safe | no links/encrypted/duplicate members, safe names, no native code, file and byte caps |
| No in-process fallback for sandbox plugins | executor sandbox branch refuses on every problem; in-process requires a catalogue handler plus `check_eligible`; imports are always `execution_mode=sandbox`, trust reviewed/untrusted, creation imported/ai_generated |
| Artifact integrity, no TOCTOU | executor hashes the stored bytes once and sends those same bytes; launcher and supervisor re-verify sha256 |
| Immutability | migration 0045 triggers on `plugin_versions` / artifacts (`IMMUTABLE_NEW`) |
| Activation requires approval | `activation_problems` requires an executed approval with quorum, evidence digest and artifact match; the generic lifecycle cannot approve; lifecycle endpoints are `AdminRequired` (CSRF) with per-admin idempotency (`tests/test_lifecycle_api_db.py` passed except the SR-12 test) |
| RE2 bounded regex, no fallback | backreferences/lookaround → `unsupported_regex`; `(a+)+$` on 100k chars in 5.7e-5 s (`tests/test_policy_regex_bounded.py` passed) |
| Conditions never execute code | JSON AST only, validated at evaluation, depth/size bounds hold incl. 5000-deep nesting (new test `test_conditions_never_execute_code_and_bounds_hold`) |
| Compiler graph checks | cycles, forward refs, unbounded foreach, too many steps rejected (new test `test_compiler_rejects_cycles_forward_refs_and_unbounded_foreach`) |
| Fencing | `finish_graph_step`, `renew_lease`, `save_checkpoint`, ledger begin/commit all fenced on (fence, lease_owner, status running) (`tests/test_graph_fencing_db.py`, `tests/test_graph_ledger_db.py` passed) |
| Runtime API access control | owner scoping 404, CSRF 403, idempotency 409, reconcile admin-only and uncertain-only are implemented in `runtime.py` and covered by `tests/test_runtime_api_db.py` (see test-run note below); ORM parameters only, no raw SQL; `resolve_refs` scoped by correlation id and user |
| python-only scope | covers `asyncio.to_thread` and tasks (new passing test); gateway/provider/claude_cli hooks check the scope (`tests/test_policy_python_only.py` passed) |
| Retention protects audit data | ledger, audit and `ai.usage` never deleted; runs with any ledger row kept; batches use `SKIP LOCKED` (`tests/test_retention_db.py` passed) |

## Tests and results

Environment: venv `/home/svskhd8/work/venv-phase1-stab`, `nice -n 15`, disposable Postgres 17
and Redis containers, image `aureon-sandbox:dev`, one sandbox container at a time.

New tests (all lint-clean with ruff):

* `tests/test_security_review_unit.py`: 6 passed, 6 xfailed (SR-01, SR-02 x2, SR-08, SR-11,
  SR-12). With `--runxfail` the 6 fail for the stated reason.
* `tests/test_security_review_db.py`: 4 xfailed (SR-03, SR-04, SR-05, SR-07); with
  `--runxfail` all 4 fail as described (SR-04 raises `UniqueViolation uq_orch_task_steps_key`
  from `run_once`).
* `tests/test_security_review_sandbox_docker.py` (`SANDBOX_TEST_DOCKER=1 -m sandbox`):
  3 xfailed (SR-06); with `--runxfail` all 3 fail as described; no labelled container left.

Existing suites (`test_sandbox_unit`, `test_policy_resolve`, `test_policy_python_only`,
`test_policy_regex_bounded`, `test_workflow_compiler`, `test_workflow_conditions`,
`test_runtime_api_unit`, `test_runtime_api_db`, `test_retention_db`, `test_graph_fencing_db`,
`test_graph_ledger_db`, `test_lifecycle_api_db`, `test_policy_stop_scope_db`):
300 passed, 10 failed.

* `test_lifecycle_api_db.py::test_pinned_checksums_for_the_workflow_compiler` fails because of
  SR-12 (built-in not verified); `test_policy_closure.py` has 3 SR-12 failures.
* 9 of the `test_runtime_api_db.py` tests fail in this environment with `TimeoutError` from
  `asgi_lifespan` startup (5 s default) under `nice -n 15` on a loaded host (load ≈ 4-5);
  the app startup also performs the catalogue sync, which with SR-12 logs and records a
  conflict for every built-in. Not confirmed whether they pass on an idle host or after the
  lock is regenerated; the access-control claims for the runtime API above are therefore from
  code reading plus the test source, not from a green run here.

Commands:

```
export TEST_DATABASE_URL=postgresql+asyncpg://postgres:test@127.0.0.1:55525/aureon_test
export TEST_REDIS_URL=redis://127.0.0.1:56525/15
PYTHONPATH=. nice -n 15 python -m pytest -q tests/test_security_review_unit.py tests/test_security_review_db.py
SANDBOX_TEST_DOCKER=1 PYTHONPATH=. nice -n 15 python -m pytest -q -m sandbox tests/test_security_review_sandbox_docker.py
# add --runxfail to see each finding reproduce
```
