# Phase 3: security report

- **Scope:** the integrated branch `feat/phase3-runtime` (backend) and `feat/phase3-runtime-workspace` (Astra).
- **Independent review:** a separate read-only reviewer examined commit `7caffee` and gave each finding an executable reproduction test (`tests/test_security_review_*.py`). Unfixed findings stay `xfail(strict=True)`, so a later fix flips them. Full write-up: `phase3-notes/security-review.md`.
- **Result:**
  - No finding breaks the container boundary: network none, read-only rootfs, `CapDrop ALL`, no-new-privileges, seccomp, uid 65532 and cgroup limits were all verified in code and by Docker tests.
  - All high and medium findings are fixed. Low findings are fixed or documented with the reason.

## 1. Findings and resolution

| ID | Severity | Finding | Resolution | Commit | Test |
|---|---|---|---|---|---|
| SR-12 | High (availability) | The closure lock was stale after the merge, so every built-in was refused with `integrity_mismatch` | Lock regenerated (no closure is recorded in production yet). **Also found by the lead:** the recorded checksum included third-party versions, and the DB value is immutable, so any image rebuild that resolved a different pydantic would have disabled every built-in for good. The recorded value is now the code-only checksum. Dependency drift is logged (`plugin_dependency_drift`) and fails CI's `--check-distributions`, but is never a refusal. CI runs both closure gates. | c1e894b, ee1db6a | `test_sr12_*`, `test_dependency_drift_is_reported_not_refused` |
| SR-01 | Medium | Plugin JSON Schema `pattern` checks ran on Python's backtracking `re` in the worker, so a crafted schema plus output could stall the event loop | `pattern`, `patternProperties` and `additionalProperties` now run on RE2 (`app/plugins/schema_check.py`): linear time and memory-capped. A pattern RE2 cannot compile makes the schema unusable (fail closed). | 3437a7b | `test_sr01_*` (2) |
| SR-03 | Medium | Revocation was not enforced by the engine | Enforced at dispatch (`plugin_revoked`), at heartbeat (`cancel_at_heartbeat` kills sandbox runs; `finish_flagged` records a violation) and on dependents (`upstream_revoked`) | ee1db6a (dae3019) | `test_sr03_*`, `test_wire_db.py` |
| SR-04 | Medium | Foreach child keys were cut to 64 characters, so they could collide, and the resulting UniqueViolation stalled every claim pass | Foreach keys are limited to 58 characters at compile (`step_key_too_long`). Child keys are never truncated. Each run advances in its own savepoint, so a failing run is isolated (`advance_failed`, 60 s delay). | ee1db6a | `test_sr04_*` (3) |
| SR-02 | Low/Medium | Schema expansion in the compiler was unbounded (exponential `anyOf`; self-reference raised RecursionError and a 500) | Memoised walk, limited to 10 000 nodes and depth 32. Self-reference gives `schema_too_complex`. | ee1db6a | `test_sr02_*` (2) |
| SR-05 | Low | An owner could cancel and then retry a run to re-queue an `uncertain` step without an admin reconcile | `retry_run` never re-queues `uncertain` steps | ee1db6a | `test_sr05_*` |
| SR-06 | Low (defense in depth) | The supervisor's in-process checks could be evaded: (a) `chdir` bypassed the file-path policy; (b) the plugin could write `/proc/1/fd/1` and forge the supervisor's result line; (c) the plugin can close its violation channel | (a) `os.chdir`/`os.fchdir` denied. (b) PID 1 is set `PR_SET_DUMPABLE 0`, so `/proc/1/*` is root-owned. (c) **Accepted:** the plugin controls its own output channel by design; it cannot forge resources measured by PID 1. The kernel boundary is the control. | be06ff6 | `test_sr06_*` (2 pass, 1 xfail strict) |
| SR-07 | Low | Retention deleted executions that a retryable (failed or cancelled) run still needed | Those executions live as long as their run | c3ef689 | `test_sr07_*` |
| SR-08 | Low | The python-only scope does not follow `threading.Thread` or `run_in_executor`; the whisper path was unguarded | Whisper transcription now refuses inside python-only. **Accepted:** the thread gap remains, but no model path uses raw threads (`asyncio.to_thread` copies the context and is covered). Phase 4 must keep model calls off raw threads. | b112deb | `test_sr08_*` (1 pass, 1 xfail strict) |
| SR-09 | Low (hardening) | `sandbox-launcher` mounts the raw Docker socket read-write | **Accepted, documented.** It is the one narrowly scoped launcher the brief requires. It builds and asserts every container config, takes a token, allows a single image, has no ports and no env file, sits only on an internal network, and its socket group fails closed. A filtering socket proxy cannot constrain the create body, so it would add little. The real mitigations are gVisor (needs sudo) or rootless Docker. Pinned by `test_compose_hardening.py`. | 6f29300 | `test_no_docker_socket_except_the_read_only_proxy` |
| SR-11 | Low/Info | Ledger keys were cut to 200 characters, so two effects could collide | Long keys keep a prefix and end with `:h:<sha256>` | ee1db6a | `test_sr11_*` |
| SR-10 | Info | Non-admin owners saw worker id, sandbox id and lease fences | Run detail removes those fields for non-admins. Event details still carry `worker_id` (low value). | c3ef689 | `test_graph_run_detail_matches_durable_rows` |
| SR-13 | Info | Smaller observations | A missing `sandbox_image` pin is now refused (`sandbox_image_mismatch`). The legacy Freefall cancel path is admin-scope only. The executor timeout not promptly cancelling the launcher call is harmless: the launcher enforces its own deadline. | c3ef689 | — |

## 2. Controls verified as sound (reviewer evidence plus lead re-runs)

- **Launcher:**
  - refuses any weakened container config before create;
  - service token is compared in constant time;
  - body capped at 16 MiB;
  - secrets travel only on stdin;
  - frame parsing is bounded;
  - bundle unpacking is safe (no links, `.so`/`.pyc` or duplicates; size and count caps).
- **No silent downgrade:** a sandbox-mode version never runs in-process. The artifact hash is verified before the policy check, and the bytes that were verified are the bytes that run (no hash-then-swap gap).
- **Approval and integrity:** activation is approval-gated (an `ApprovalGate` of kind `plugin.version`); immutability triggers protect versions and artifacts; the ledger has no DELETE grant.
- **Regex:** RE2 with no fallback to Python `re`, for both plugin patterns (`regex_engine.py`) and schema patterns (`schema_check.py`).
- **Conditions:** a declarative AST only: no eval, exec, compile or regex.
- **Graph:** the compiler rejects cycles, invalid refs, unbounded loops and incompatible schemas before anything runs. Fencing prevents writes from stale workers.
- **Runtime API:** owner scoping (404 on someone else's run), CSRF, `Idempotency-Key` replay and conflict, admin-only reconcile.
- **Retention:** never touches the ledger, audit, approvals or `ai.usage`.
- **Containment by test.** Docker tests with hostile plugins confirm each attack below is classified as shown:
  - reading `/etc/shadow`, network access, subprocess, ctypes and exec are `policy_violation`;
  - a memory bomb is `memory_limit`; a CPU spin is `cpu_limit`, even with SIGXCPU ignored; a fork bomb is `pids_limit`;
  - an infinite sleep is `wall_timeout`; oversized output is `output_too_large`; filling the tmpfs is `disk_quota`;
  - a modified artifact is `integrity_mismatch` (no container is started); an unauthorized AI call is `python_only_model_call`.

## 3. Unified policy (`app/runtime/policy.py`)

`resolve_policy()` is the one decision used by `check_eligible` (in-process), the sandbox path, the compiler (`stage="compile"`) and the dispatch gate. It covers:
- **filesystem, network and secrets:** network none and filesystem none are the only values accepted until an egress proxy exists; only granted secrets;
- **CPU, memory and duration:** limits are clamped to the `SANDBOX_MAX_*` settings;
- **side effects:** `stop` is task-scoped through `authorize_stop_target`; writes and stops need an owning user;
- **approvals, trust and ownership**, and artifact integrity.

Its output carries a deterministic `policy_digest`, recorded on each execution.

## 4. Remaining risks (owner decisions)

1. **gVisor is not installed (needs sudo).** Untrusted plugins are refused on this host. Hardened runc shares the host kernel.
2. **The Docker socket is read-write in the launcher (SR-09).** The launcher is off by default (profile `sandbox`, `SANDBOX_ENABLED=false`).
3. **The python-only thread gap (SR-08)** and **the violation-channel close (SR-06c)** are documented; neither has a current exploit path.
4. **The server CI gate (TD-07) needs sudo** and is still outstanding.
