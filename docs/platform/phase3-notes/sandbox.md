# Phase 3 workstream A: secure Python sandbox (handover notes)

Branch `p3/sandbox` (based on `feat/phase3-runtime` 76b94db). Not pushed, not deployed.
The sandbox is **off by default** (`SANDBOX_ENABLED=false`; the compose service sits behind
profile `sandbox`). No draft or untrusted plugin was activated. No migration was added
(reserved 0046 is still unused).

## What was built

| Piece | File | Notes |
|---|---|---|
| Supervisor (PID 1 in the container) | `app/sandbox/supervisor.py` | stdlib only. Reads one framed job (`AUREON-JOB 1 <len>\n` + JSON) on stdin and checks it: entrypoint regex, sha256, base64, limit ranges, secrets `str->str`. Verifies the bundle sha256 and unpacks the zip safely (safe names; no links, encrypted or duplicate members; no `.so/.pyd/.pyc`; at most 512 files; byte cap; files 0400). Forks the plugin into its own process group with rlimits: CPU soft/hard+1, DATA, AS, FSIZE, NOFILE, CORE=0, MEMLOCK=0, MSGQUEUE=0, RTPRIO=0. Installs an audit hook in the child. Enforces the wall deadline, then `kill(-1, SIGKILL)` (only when it is PID 1). Reads rusage, and cgroup `memory.events oom_kill` and `pids.events max`. Prints exactly one JSON line. Outside a container it refuses to run (`not_pid1`, exit 2). |
| Image | `sandbox/Dockerfile` | `python:3.12-slim@sha256:b18b261e1b49...ab30` build stage. Removes pip/ensurepip/idle/tkinter/lib2to3/pydoc and `*-config`, precompiles the stdlib, strips setuid/setgid bits, creates user 65532. Then flattens onto `scratch`, so none of the base ENV (GPG_KEY etc.) is inherited. Entrypoint `python -I -S -B /opt/aureon/supervisor.py`, `USER 65532:65532`. |
| seccomp | `sandbox/seccomp.json`, `sandbox/build_seccomp.py`, `sandbox/vendor/` | Generated deterministically from moby `docker-v29.9.2` `vendor/github.com/moby/profiles/seccomp/default.json` (upstream sha256 `785b2429...9334`, Apache-2.0 licence kept). Every change is documented in the generator's docstring: (1) drop cap-conditional rules, (2) drop the minKernel ptrace/process_vm rule, (3) remove memfd_create, memfd_secret, execveat, name_to_handle_at, fanotify_mark and legacy AIO, (4) personality only 0x0/0xffffffff, (5) socket only AF_UNIX/INET/INET6, (6) clone namespace mask unconditional, clone3 returns ENOSYS, (7) explicit EPERM deny list. `python3 sandbox/build_seccomp.py --check` fails if the JSON drifts. Output sha256 `4dce5b88af0fd22a09082a3967dca6f0ef0788d0f900db4f1521bd97dfe32cee`. |
| Launcher | `app/sandbox/launcher.py` | `DockerSandboxLauncher`: Docker Engine API v1.47 over the unix socket (httpx), with stdin/stdout through a hijacked attach. Builds the container config itself and `_assert_hardened` refuses any deviation before create. The config: NetworkMode none, read-only rootfs, tmpfs `/tmp` noexec/nosuid/nodev, IpcMode none, private cgroupns, CapDrop ALL, no-new-privileges, inline seccomp, user 65532, PidsLimit, Memory=MemorySwap, NanoCpus, no logs, labels. The launcher also enforces an image allowlist (one configured image), runtime probing (`runsc` → `runsc`, else `runc_hardened`), a concurrency semaphore, an outer deadline and kill, always-remove in `finally`, and an orphan reaper (labels + name prefix + image + past deadline). |
| Launcher service | `app/sandbox/service.py`, `app/sandbox/wire.py`, `app/workers/sandbox_launcher.py` | Starlette: `POST /v1/run`, `POST /v1/jobs/{id}/cancel`, `GET /v1/health`. Bearer token of at least 32 chars, checked with `hmac.compare_digest`. Body capped at 16 MiB. A client disconnect cancels the job. 60s reaper loop. `env_file=None`: the service reads only `SANDBOX_*`. |
| Client | `app/sandbox/client.py` | `HttpSandboxRunner` (implements `SandboxRunner`). Mapping: connect error → `refused/launcher_unavailable`; any other transport error → `failed/launcher_lost`; 401 → `launcher_unauthorized`; any other non-200 → `launcher_refused`. Cancelling calls the cancel endpoint. |
| Compose | `compose.yaml` | `sandbox-launcher` (profile `sandbox`, `<<: *hardened`). It is the only service that mounts the Docker socket. It has `group_add ${DOCKER_SOCKET_GID:-65534}` (fail closed), seccomp bind-mounted read-only, no ports and no env_file. It sits on its own `aureon-sandbox` network (`internal: true`), shared only with `orchestrator-worker`. The only change to other services is that network on orchestrator-worker. |
| Executor | `app/plugins/executor.py` | The `execution_mode=sandbox` branch, covered in the next section. |
| Protocol | `app/sandbox/protocol.py` | Additive: `SandboxResult.failure_kind` (`plugin`/`exception`/`invalid_output`/`internal`) and `timings` (dict of ms). |

### Executor sandbox branch

The branch never falls back to in-process: every problem is a refusal. Checks run in this order:

1. Probe the runner.
2. `resolve_policy`.
3. Load the artifact and verify its sha256 and size (`integrity_error`: `artifact_missing` / `integrity_mismatch`).
4. Check `sandbox_image` against the configured image.
5. Entrypoint: `source_ref`, or the manifest's entrypoint; a manifest that names a different one is `entrypoint_mismatch`.
6. Input refs and input size.
7. JSON Schema (Draft 2020-12) for input and config. An invalid stored schema fails closed (`schema_unavailable`).
8. Secrets: only the granted names, from an injected `secret_provider`, never from env.
9. Build the `SandboxJob`.

Output is schema-checked and size-checked again in the executor. Status mapping:

| Sandbox result | Execution status / error class |
|---|---|
| failed + plugin | `plugin_error` |
| failed + invalid_output | `invalid_output` |
| failed (other) | `internal_error` |
| timed_out | `timeout` |
| cancelled | `cancelled` |
| resource_exhausted | `resource_exhausted` |
| policy_violation | `policy_violation` |
| refused | status `refused` with `integrity_error` or `isolation_unavailable`; never retry-eligible |

`Hooks.cancelled` works on both paths: in-process abandons the wait; the sandbox kills the container.

New columns are filled on every path: `isolation`, `worker_id`, `fence`, `queued_at`, `queue_ms`, `sandbox_id`, `cpu_ms`, `peak_memory_bytes`, `resource_source`, `policy_digest`, `policy_violations`, `artifact_sha256`. Anything not measured stays NULL, with `resource_source="unknown"`. In-process peak memory is always NULL (the worker RSS is not the plugin's).

## Tests and results (this host, 2026-12-23)

| Suite | Command (env as below) | Result |
|---|---|---|
| Unit | `pytest tests/test_sandbox_unit.py` | **102 passed** |
| Docker containment (hostile plugins) | `SANDBOX_TEST_DOCKER=1 pytest -m sandbox tests/test_sandbox_docker.py` | **19 passed** |
| Executor end to end, Postgres 17 | `SANDBOX_TEST_DOCKER=1 pytest -m "db and sandbox" tests/test_sandbox_executor_db.py` | **10 passed** (6 without Docker, 4 skipped) |
| Existing plugin regression (targeted) | `tests/test_plugins_{executor,orch,demos,api}_db.py`, `tests/test_plugins_runtime_unit.py` | **82 passed** (see blocker 1) |
| ruff 0.17.8 | `ruff check` + `ruff format --check` on app, tests, sandbox | clean |

Environment: throwaway `postgres:17` on 127.0.0.1:55521 and `redis:7-alpine` on 127.0.0.1:56521. Every run used `nice -n 15`, with at most one sandbox container at a time. No labelled container was left after any run.

The Docker tests prove:

- **Files:** reading `/etc/shadow` or other host paths, and writing outside `/tmp`, are policy_violation.
- **Network and processes:** sockets, subprocess, ctypes and exec are policy_violation.
- **Secrets:** they reach the plugin only as an argument, never through env.
- **Memory:** a single memory bomb and a forked memory bomb (cgroup OOM) are memory_limit.
- **CPU and time:** a CPU spin is cpu_limit, even with SIGXCPU ignored (hard limit). A sleep is wall_timeout.
- **Cancellation** works.
- **Process limits:** a fork bomb, and a setsid escape attempt, are pids_limit.
- **Output and disk:** too much output is output_too_large. Filling the tmpfs is disk_quota.
- **Classification:** plugin errors, crashes and invalid output are classified correctly.
- **Refusals with no container created:** a modified artifact, and insufficient isolation.
- **Orphans:** orphaned containers are reaped.

A probe of the container boundary *without* the supervisor shows:

- **Identity and privileges:** uid/gid 65532, CapEff/CapBnd 0, NoNewPrivs 1, Seccomp 2.
- **Environment:** only HOME, HOSTNAME, LANG, PATH.
- **Filesystem:** `/etc` and `/usr` are EROFS. Exec from `/tmp` is EACCES. A full tmpfs is ENOSPC. No host paths.
- **Network:** only `lo`. Egress to 1.1.1.1 and to the bridge gateway is ENETUNREACH. DNS fails. Netlink and packet sockets are EPERM.
- **Syscalls and memory:** memfd is EPERM, and there is no `/dev/shm`. clone3 returns ENOSYS. `personality(LINUX32)` is EPERM.
- **Processes:** `/proc/<parent>/mem` is EACCES. Forks stop at the pids limit.

The executor DB tests cover:

- An imported **reviewed** plugin succeeds in the sandbox, with all columns checked. An idempotent replay does not run it again.
- **Untrusted needs runsc:** on this host it is refused as `isolation_insufficient` and the runner is never called.
- `SANDBOX_MIN_ISOLATION_UNTRUSTED=runc_hardened` (test-only override) with five hostile workloads gives: read → policy_violation, memory → memory_limit, spin → cpu_limit, sleep → wall_timeout, network → policy_violation.
- A tampered artifact is `integrity_mismatch`.
- `SANDBOX_ENABLED=false`, or no isolation available, is refused as `isolation_unavailable` and never runs in-process.
- Draft lifecycle and approval_required are refused. Invalid input or config fails schema validation.
- Only granted secrets reach the job.
- An output contract violation is `invalid_output`.
- Cancellation works on both the in-process and sandbox paths.
- The in-process accounting columns are filled.

## Measurements (this host; runc, Docker 29.9.2, kernel 6.8)

| Measurement | Value |
|---|---|
| Image `aureon-sandbox:dev` | `sha256:1048ef962d77004d9da48018e1feac5d301d5a00b23ed9456be1f8481fabe004`, 171.7 MB on disk |
| Trivial plugin, warm, launcher total | 303–409 ms: create 54–110, start 82–112, run 191–238 |
| Trivial plugin, cold first run | ~1.2 s |
| Trivial plugin, through the executor including DB | 1.63 s on the first run of the session (create 257 ms), then ~0.4 s |
| Trivial plugin CPU | 4–10 ms |
| Trivial plugin peak RSS (rusage) | 12.8–13.5 MB |
| Memory bomb, 96 MB limit | peak 96.8 MB, then memory_limit |
| CPU limit 2 s | killed at 1998 ms CPU; 2969 ms when SIGXCPU is ignored (hard limit) |
| Wall timeout 3 s | killed at 3.34 s total |
| Cancel | ~1.5–1.6 s from start to removal |

## Limitations (documented, not hidden)

1. **No gVisor.** `runsc` is not installed, and installing it needs sudo, so it was not installed. On this host the strongest isolation is `runc_hardened`. With the default `SANDBOX_MIN_ISOLATION_UNTRUSTED=runsc`, **untrusted plugins are refused here**. Installing gVisor needs owner approval: `runsc` and a `runtimes` entry in `daemon.json`, then a daemon restart.
2. The audit hook is **defense in depth only**. The kernel boundary (seccomp, no caps, no network, read-only fs, cgroups) is the control. A plugin can defeat the hook from Python. The Docker probe test checks the boundary without the hook.
3. `RLIMIT_NPROC` is not set: without userns it counts per uid host-wide. The cgroup `PidsLimit` is the control.
4. No AppArmor profile of our own: Docker's `docker-default` applies. No egress proxy yet, so `network != none` policies are refused.
5. Sandbox plugins with `approval_required=true` are always refused: `resolve_policy` is called with `approved=False`, because the engine does not pass an approval flag yet.
6. Plugins are stdlib-only. Third-party wheels and lockfiles are not supported yet, and native extensions are rejected at unpack.
7. Uncaught plugin exceptions are retry-eligible when the version is idempotent, as on the in-process path. `launcher_lost` (the launcher died mid-run) is `failed`/internal: the outcome is unknown.
8. Minor bug: `timings.remove_ms` is computed after the result model is built and is lost.

## Blockers and requests to other workstreams

1. **Lead / D+E (pre-existing at base 76b94db, not caused by A):** every plugin DB test errors at fixture setup. `tests/test_plugins_kit.py` `DRAFT` (`test.generated.summarise`: ai_generated, sandbox mode, no artifact) violates 0045's `ck_plugin_versions_sandbox_artifact`. I reproduced it on a clean archive of the base: 16/16 executor DB tests error. My regression runs dropped that constraint **in the throwaway DB only**. Fix it in the kit (give DRAFT an artifact or make it inproc) or in `registry.sync_catalogue`. `test_sandbox_executor_db.py` uses its own fixture and does not depend on that kit plugin.
2. **Lead:** add `jsonschema>=4.23` to `pyproject.toml` dependencies. It is used by the executor; without it, sandbox schemas fail closed. It is installed only in my venv (4.26.0).
3. **Lead:** the app `Dockerfile` should `COPY sandbox/seccomp.json` (compose bind-mounts it for now). Build and pin `aureon-sandbox` in deployment, and set `SANDBOX_IMAGE` to the digest reference.
4. **D+E (imports):** imported versions must set:
   - `source_ref` = the manifest `entrypoint` (`module:function`);
   - `artifact_sha256` / `plugins.artifacts`, as a zip bundle with `manifest.entrypoint`;
   - `sandbox_image`.

   Plugin signature: `run(input, config)` or `run(input, config, secrets)`, returning a JSON object.
5. **B (engine):** pass `worker_id`, `fence`, `queued_at` and `Hooks.cancelled` (already wired in the executor), plus an `approved` flag for approval-gated plugins (limitation 5). Pass a `secret_provider` (secret broker) when one exists.
6. **F (observability):** the execution columns, `resource.timings` and `resource.sandbox_wall_ms` are available.
7. **Config owner:** optionally add `SANDBOX_SECCOMP_PROFILE` to `Settings`. The launcher worker reads it from its own settings class today.
8. **Infra/owner:** gVisor install (limitation 1). Set `DOCKER_SOCKET_GID` in the deployment env before enabling profile `sandbox`.
9. Revision 0046 (reserved for A) is unused and can be released.
