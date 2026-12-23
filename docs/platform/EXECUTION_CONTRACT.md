# Execution contract (Phase 2)

Source of truth: `app/plugins/contract.py` (request/result/errors), `app/plugins/executor.py`
(the trusted in-process executor), `app/orchestrator/task_runner.py` (the orch bridge),
`app/orchestrator/task_store.py` (steps, leases, recovery). `execute()` runs ONE attempt of ONE
exact plugin version and leaves a durable `plugins.executions` row for it whatever happens,
except when the version itself is not registered (no FK target, executor.py:401-413).

Short refs: `contract.py`, `executor.py`, `workflows.py`, `registry.py` are under `app/plugins/`; `task_store.py`, `task_runner.py`, `tasks.py` under `app/orchestrator/`; `config.py` is `app/core/config.py`. Line numbers verified at a205c51.

## 1. `ExecutionRequest` (contract.py:330-348)

| Field | Rule |
|---|---|
| `execution_id` | UUID, default new; becomes `plugins.executions.id` |
| `correlation_id` | required trace root (orch: `orch.tasks.correlation_id`, else the task id, task_runner.py:242) |
| `workflow_id`, `workflow_version`, `run_id` (= `orch.tasks.id`), `step_id` (= `orch.task_steps.id`) | optional trace links |
| `plugin_id`, `plugin_version` | exact pin; never a range, never "latest" |
| `inputs` | literal values |
| `input_refs` | `name → "exec:<uuid>[.path]"` (§3) |
| `config` | validated against the plugin's `config_model` |
| `permission` | `PermissionContext(user_id, role, scopes)` (contract.py:322-327) |
| `idempotency_key` | 1–200 chars, unique in `plugins.executions` |
| `timeout_seconds` | optional 1–900; can only lower the plugin's limit (§5) |
| `attempt` | 1–10; `parent_event_id` optional |

## 2. `ExecutionResult` (contract.py:354-375)

`execution_id`, `status` ∈ {succeeded, failed, timed_out, refused}, `output` (None when not
retained), `output_digest`, `artifact_refs`, `started_at`, `finished_at`, `duration_ms`,
`error_class`, `error_code`, `error_message` (safe text only), `retry_eligible`, `resource`
(`wall_ms`, `cpu_ms` when known, `timeout_seconds`), `side_effects`, `ai_usage_ids` (ai.usage row
ids with this execution id), `python_only`, `replayed` (the key matched a recorded attempt).
A row still `running` is reported as `failed` (`result_from_row`, executor.py:185-208).

## 3. Pipeline (`execute`, executor.py:374-624)

| # | Step | Behaviour | Line |
|---|---|---|---|
| 1 | Version lookup | exact `(plugin_id, plugin_version)`; absent → `refused / not_eligible / unknown_plugin_version`, **no row** (the orch bridge still writes the trace event) | :394-413 |
| 2 | Idempotency | a row with the same key → `_replay` (§6); nothing runs again | :414-420 |
| 3 | Eligibility | `check_eligible` (PLUGIN_REGISTRY §5); only `permission_denied` → class `permission_denied`, else `not_eligible`, code = first reason | :426-433 |
| 4 | Spec + checksum | no in-process spec/handler → `no_inproc_handler`; `source_checksum(spec) != row.checksum` → `checksum_mismatch` | :434-441 |
| 5 | Refs | a name in both `inputs` and `input_refs` → `invalid_input/input_and_ref_overlap`; then `resolve_refs` | :446-456 |
| 6 | Input size | `json_bytes(merged) > limits.max_input_bytes` → `input_too_large` | :457-463 |
| 7 | Validation | `input_model.model_validate` / `config_model.model_validate`; message = count + top-level field names only | :464-479, :172-182 |
| 8 | Row first | INSERT … ON CONFLICT (idempotency key) DO NOTHING: pre-run failure → finished row (`refused`) + finished hook; else `status='running'` + started hook, **committed before the handler runs**. Lost race → replay the winner | :484-545 |
| 9 | Trace | `TraceContext` (correlation, workflow, run, step, execution, plugin, `retry_count = attempt−1`, inherited AI attribution) bound with contextvars | :557-573 |
| 10 | Run | sync handler `handler(ctx, inputs, config)` in `asyncio.to_thread` under `asyncio.wait_for(timeout)`; per-thread CPU via `RUSAGE_THREAD` when available | :574-577, :357-371 |
| 11 | Output | `output_model.model_validate` → `invalid_output/output_contract_violation`; size > `max_output_bytes` → `output_too_large` | :578-596 |
| 12 | Errors | `TimeoutError` → `timeout`; `PluginError` → `plugin_error` with its code/message; any other exception → `internal_error`, code = class name, text never stored | :597-604 |
| 13 | Guarded finish | `_finish`: row re-read `FOR UPDATE`; if no longer `running` (recovery closed it) the late result is discarded, nothing persisted, no hook, recovery's verdict returned | :640-657 |
| 14 | NUL | output containing U+0000 → `invalid_output/unstorable_output` | :662-668 |
| 15 | Artifacts | `side_effect=artifact`: drafts under `artifact`/`artifacts` validated (`ArtifactDraft`, ≤1 MB, size/sha256 must match) and written to `ai.artifacts` + `ai.artifact_versions` owned by `permission.user_id`; output keeps a stub with `artifact_ref = "artifact:<uuid>"`. No owner → `plugin_error/artifact_without_owner`; bad draft → `invalid_output/bad_artifact_draft` | :669-695, :109-135, :291-343 |
| 16 | Stored output | digest + byte count; stored value redacted (`data` profile); larger than `PLUGINS_MAX_STORED_OUTPUT_BYTES` → `{_aureon_truncated, bytes, preview}` (not referenceable) | :679-689 |
| 17 | Status | success, or `_status_for(class)`; a post-run "refusal" class becomes `failed` (it ran) | :697-700, :157-169 |
| 18 | Accounting | `retry_eligible = class ∈ RETRYABLE ∧ spec.retry_eligible ∧ spec.idempotent`; `ai_calls` from `ai.usage`; `python_only = ai_calls == 0` (at-finish snapshot) | :710-719 |
| 19 | Commit | row + finished hook (orch event) in one transaction | :722-727 |
| 20 | `finish_failed` | any exception in the finish → fresh session closes the row **only if still `running`** as `failed / internal_error / finish_failed`, output dropped, `retry_eligible = spec.retry_eligible ∧ idempotent`; then the finished hook in its own transaction. If even that fails, a result is returned and lease recovery closes the row later | :610-624, :730-811 |

### Reference rules

| Ref | Resolved by | Rule |
|---|---|---|
| `exec:<uuid>[.a.b.0]` | executor `resolve_refs` (:251-272) | name matches `^[A-Za-z_][A-Za-z0-9_]{0,63}$`; source row must have the **same correlation id and the same user**, else `ref_not_found` (one answer for missing/foreign: no existence oracle); must be `succeeded` (`ref_not_succeeded`); output retained (`ref_output_not_retained`); path ≤ 8 segments of dict keys / list indexes (`ref_path_not_found`) (REF_RE :91-94) |
| `step:<ordinal>[.path]` | orch only: validated at task creation to point to an **earlier plugin step** (task_store.py:153-164); rewritten at run time to `exec:<that step's execution_id>` from the step's output (task_runner.py:173-196) | target step not `succeeded` or without an execution → `unresolved:<ref>`, which the executor refuses as `unresolved_reference/malformed_ref` |
| `step:<key>[.path]` | workflow definitions (workflows.py:36-38): refs only to earlier keys (:115-126); converted to `step:<ordinal>` by `start_run` (:232-240) | |

Never a file path or URL (executor.py:11-12). Evidence: `tests/test_plugins_executor_db.py:164`.

## 4. Error classes, statuses, orch codes, retries

| `ErrorClass` (contract.py:292-306) | Status | orch step code (`orch_code`, task_runner.py:117-124) |
|---|---|---|
| `invalid_input`, `invalid_config`, `input_too_large`, `not_eligible`, `permission_denied`, `unresolved_reference` | `refused` before run (`failed` if raised after run) | `plugin_<class>` (final) |
| `invalid_output`, `output_too_large`, `plugin_error` | `failed` | `plugin_<class>` (final) |
| `timeout` | `timed_out` | `timeout` + `timed_out=True` if `retry_eligible`, else `plugin_timeout` |
| `internal_error` | `failed` | `upstream_error` if `retry_eligible`, else `plugin_internal_error` |

`RETRYABLE = {timeout, internal_error}` (contract.py:309). The orch then applies its unchanged rules
(`app/orchestrator/tasks.py`): `classify_error` turns a timed-out non-idempotent step into
`outcome_unknown` (:102-110); `should_retry` retries an idempotent step on `TRANSIENT =
{unreachable, not_configured, timeout, upstream_error}` while attempts remain, with backoff
`base·2^(attempt−1)` capped by `ORCH_TASK_RETRY_CAP_SECONDS` (:62-99). An unexpected exception in
the bridge itself is final `plugin_internal_error` (task_runner.py:86-92). Each retry is a new
execution row. Evidence: `tests/test_plugins_runtime_unit.py:163`,
`tests/test_plugins_orch_db.py:237`, `:282`, `tests/test_plugins_review_unit.py:21`.

## 5. Idempotency key and timeout

| Item | Rule | Where |
|---|---|---|
| Orch key | `orch-{step_id}-a{attempt}`: a retry is a new execution; a re-dispatch of the same attempt replays | task_runner.py:304-306 |
| Step timeout | at creation `min(asked or plugin limit, plugin limit, ORCH_TASK_LEASE_SECONDS − 15)`; only an *explicit* step timeout above the lease cap is refused (`timeout_exceeds_lease`); a plugin's own longer limit is clamped | task_store.py:344-381, `LEASE_MARGIN_SECONDS = 15` :54 |
| Executor timeout | `min(request.timeout_seconds or limit, limit)` | executor.py:549-551 |
| Default cap | lease default 120 s (config.py:509) → 105 s | |

Evidence: `tests/test_plugins_orch_db.py:521`, `tests/test_plugins_catalogue_db.py:153`.

## 6. Replay and stale attempts (`_replay`, executor.py:818-865)

| Existing row with the key | Result |
|---|---|
| different plugin/version/user | `refused / idempotency_conflict` (nothing written) |
| `running`, `started_at + plugin timeout + 60 s` (`STALE_GRACE_SECONDS`, :88) in the future | `refused / execution_in_progress` |
| `running`, deadline passed | `abandon_running` closes it as `timed_out / worker_lost` (+ finished hook), returned with `replayed=True` |
| finished | returned as recorded, `replayed=True` (even if the version was revoked since: nothing runs) |

Evidence: `tests/test_plugins_executor_db.py:129`, `:146`, `:295`.

## 7. Lease recovery for plugin steps

`recover_expired` (task_store.py:986-1034) takes back `running` tasks whose `locked_until` passed;
for a plugin step `_recover_plugin_step` (:1037-1063) looks up the execution of the step's current
attempt (`latest_for_step`, executor.py:913-922):

| Execution found | Outcome fed to `finish_step` |
|---|---|
| none (worker died before the row) | generic `timeout`: retried if idempotent with attempts left, else `outcome_unknown` |
| finished | its recorded result: kept, **not re-run** |
| still `running` | closed `timed_out / worker_lost`, `retry_eligible = version.retry_eligible ∧ idempotent` (executor.py:868-910), event `plugin_execution_finished` by `recovery`, then mapped by `orch_code` |

If the original thread later finishes, step 13 discards its result. Evidence:
`tests/test_plugins_orch_db.py:383`, `:406`, `:427`; `tests/test_plugins_review_db.py:105`, `:129`.

## 8. What a handler sees (`PluginContext`, contract.py:378-391)

`execution_id`, `correlation_id`, `plugin_ref`, `side_effects` (append via
`record_side_effect(kind, **detail)`, values cut to 200 chars), `artifact_refs`. No database
session, no settings, no secrets (contract.py:380). Recorded side effects are stored redacted
(`preview` profile, executor.py:706). `ctx.artifact_refs` is not read by the executor (artifacts
come only from the validated output, step 15). Handlers raise `PluginError(code, message)` with
data-free text (contract.py:312-319).

## 9. Limits of in-process execution (Phase 2)

| Limit | Consequence | Phase 3 (PROPOSED) |
|---|---|---|
| A timed-out thread cannot be killed (`asyncio.wait_for` cancels the await, not the thread) | the thread is abandoned, its result ignored (executor.py:30-31); it keeps a worker thread until it returns | sandbox process with a hard kill |
| `memory_mb`, `cpu_seconds` | declared and stored, **advisory** in-process (contract.py:136-137); CPU is measured, not capped | cgroup limits in the sandbox ([07-security-sandbox.md](07-security-sandbox.md)) |
| `network`, `filesystem` declarations | not enforced in-process; only `trust=builtin`, `creation_method=builtin`, `inproc` code is eligible | egress proxy, scratch dir |
| Untrusted code | never executable: imported/AI-generated specs must be `sandbox` with no handler (contract.py:233-237) | sandbox runner |
