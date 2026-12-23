# Phase 3: sandbox architecture

This is how Aureon runs plugin code that is not built into the platform: imported, generated or untrusted plugins. It describes the integrated branch `feat/phase3-runtime`.

Related documents:
- Workstream handover with full detail: `phase3-notes/sandbox.md`.
- Security findings: `PHASE_3_SECURITY_REPORT.md`.

## 1. Principles

1. **In-process is for built-in code only.** A version with `execution_mode=sandbox` never falls back to in-process execution; every problem is a refusal (`isolation_unavailable`, `integrity_error`, `not_eligible`).
2. **One process holds the Docker socket: the sandbox launcher.**
   - The API, the workflow worker and plugin code never reach container management.
   - The worker talks to the launcher over an internal network, with a bearer token, through three endpoints.
3. **The kernel boundary is the control.** That boundary is seccomp, all capabilities dropped, no network, a read-only filesystem, cgroup limits and a non-root user. The in-process audit hook is defense in depth only.
4. **Unknown is never zero.** Any resource the runtime did not measure is stored as NULL with `resource_source = "unknown"`.

## 2. Components

```
orchestrator-worker ──(aureon-sandbox, internal network; Bearer token)──► sandbox-launcher ──unix socket──► dockerd
      │ executor: policy, integrity, schemas, secrets                         │ builds and asserts the
      │ HttpSandboxRunner (app/sandbox/client.py)                             │ container config itself
      ▼                                                                       ▼
 plugins.executions (durable)                                   one container per execution:
                                                                supervisor (PID 1) ─fork─► plugin child
```

| Component | Code | Role |
|---|---|---|
| Executor sandbox branch | `app/plugins/executor.py` (`_prepare_sandbox`, `_apply_sandbox_result`) | Probes the runner, verifies the artifact, then `resolve_policy`, then checks the image pin, entrypoint, input refs and size, and JSON Schemas (RE2 regex keywords, `app/plugins/schema_check.py`), and fetches the granted secrets. Builds the `SandboxJob` and maps the result back. |
| Runner client | `app/sandbox/client.py` | `HttpSandboxRunner`; transport errors map to `launcher_unavailable` / `launcher_lost` / `launcher_unauthorized` / `launcher_refused`. |
| Launcher service | `app/sandbox/service.py`, `app/sandbox/wire.py`, `app/workers/sandbox_launcher.py` | Starlette: `POST /v1/run`, `POST /v1/jobs/{id}/cancel`, `GET /v1/health`. Token ≥ 32 chars compared with `hmac.compare_digest`; body capped at 16 MiB; reads only `SANDBOX_*` settings. |
| Launcher | `app/sandbox/launcher.py` | Docker Engine API v1.47 over the unix socket. Builds the container config and refuses any deviation (`_assert_hardened`). Only one allowed image; probes for `runsc`; concurrency semaphore; outer deadline and kill; always removes the container; reaps orphans. |
| Supervisor | `app/sandbox/supervisor.py` | Standard library only. Validates one framed job from stdin, unpacks the bundle safely and forks the plugin child with rlimits. Enforces the deadline and kills the whole process tree. Measures with rusage and the cgroup counters, then prints exactly one JSON result line. |
| Image | `sandbox/Dockerfile` | CPython 3.12 standard library only. Base pinned by digest; no pip, compilers or curl; setuid/setgid bits stripped; flattened onto `scratch`; `USER 65532`. |
| seccomp | `sandbox/seccomp.json`, `sandbox/build_seccomp.py` | Generated deterministically from the moby `docker-v29.9.2` default profile, with documented removals: memfd, execveat, legacy AIO, clone3 returns ENOSYS, socket families limited to UNIX/INET/INET6, and others. Profile sha256 `4dce5b88…2cee`. |
| Compose | `compose.yaml` service `sandbox-launcher` (profile `sandbox`) | Mounts the socket, plus `seccomp.json` read-only. No ports, no env file. Socket group `${DOCKER_SOCKET_GID:-65534}`, which fails closed when unset. Only network: `aureon-sandbox` (`internal: true`), shared with `orchestrator-worker`. |

## 3. Per-execution container

The launcher creates exactly this configuration and asserts it before create:

- **Isolation:** `NetworkMode: none`, `IpcMode: none`, private cgroup namespace; no binds, no volumes, no devices, no Docker socket.
- **Filesystem:** read-only rootfs; `/tmp` is a size-capped `noexec,nosuid,nodev` tmpfs, which is the only writable path.
- **Privileges:** `CapDrop: ALL`, `no-new-privileges`, inline custom seccomp; user `65532:65532`.
- **Limits:** `PidsLimit`, `Memory = MemorySwap` (no swap), `NanoCpus`.
- **Logging and labels:** `LogConfig: none`; labels `aureon.sandbox=1` plus the execution id, run id and step id.
- **I/O:** the job goes in on stdin through a hijacked attach and the result comes out on stdout. Secrets travel only inside the stdin frame, never in env, labels or logs.
- **Runtime:** `runsc` (gVisor) when the daemon has it, otherwise hardened `runc`.

Inside the container:
- The supervisor applies `RLIMIT_CPU` (soft, hard+1), `DATA`, `AS`, `FSIZE`, `NOFILE`, `CORE=0`, `MEMLOCK=0`, `MSGQUEUE=0` and `RTPRIO=0` to the plugin child, in its own process group.
- An audit hook refuses subprocess, sockets, ctypes, exec, `os.chdir` and imports of denied modules. It also refuses file access outside the bundle, scratch and stdlib roots.
- PID 1 is made non-dumpable (`PR_SET_DUMPABLE 0`) before the fork, so the plugin (same uid) cannot open `/proc/1/fd/*` or `/proc/1/mem`.

## 4. Isolation levels and the unified policy

`app/runtime/policy.py` `resolve_policy()` is the single eligibility decision. Isolation levels rank `inproc` < `runc_hardened` < `runsc`.

| Trust | Required isolation (default settings) | On this host |
|---|---|---|
| built-in | `inproc` | runs |
| reviewed (imported, approved) | `SANDBOX_MIN_ISOLATION_REVIEWED=runc_hardened` | runs in hardened runc |
| untrusted | `SANDBOX_MIN_ISOLATION_UNTRUSTED=runsc` | **refused** (`isolation_insufficient`): gVisor is not installed |

A sandbox execution also requires all of the following:
- `SANDBOX_ENABLED=true`, a reachable launcher and an artifact whose stored bytes hash to the version's `artifact_sha256`. The artifact is verified before the policy check (`integrity_ok`).
- The configured image equals the version's pinned `sandbox_image`.
- An executed `plugin.version` approval (`approval_request_id`).
- Only secrets that approval granted (`registry.granted_secrets`).
- `network = none`: no egress proxy exists, so any other network policy is refused.

## 5. Result mapping and accounting

| Sandbox result | Execution |
|---|---|
| failed: plugin / invalid_output / other | `plugin_error` / `invalid_output` / `internal_error` |
| timed_out, cancelled, resource_exhausted, policy_violation | same class |
| refused | status `refused`, `integrity_error` or `isolation_unavailable`; never retried |

- **Execution columns:** `isolation`, `worker_id`, `fence`, `queued_at`, `queue_ms`, `sandbox_id`, `cpu_ms`, `peak_memory_bytes`, `resource_source` (`rusage` | `cgroup` | `unknown`), `policy_digest`, `policy_violations`, `artifact_sha256`.
- **In-process:** `peak_memory_bytes` is always NULL, because the worker's RSS is not the plugin's.
- **Trace events:** `sandbox_started`, `sandbox_finished`, `isolation_refused` and `policy_violation`, derived from the execution row (`app/plugins/exec_trace.py`).

## 6. Measurements (this host: 4 CPU, runc, Docker 29.9.2, kernel 6.8)

| Measurement | Value |
|---|---|
| Image `aureon-sandbox:dev` (after the SR-06 fix) | `sha256:d5de43a4c3b045a4005a063130ce4d1a70763dc7c6c66c1c8ad131e88dee0cdc`, 171.7 MB |
| Trivial plugin, warm, launcher total | 303–409 ms: create 54–110, start 82–112, run 191–238 |
| Cold first run | ~1.2 s |
| Through the executor, including the database | ~0.4 s warm |
| Memory limit 96 MB | stopped at a 96.8 MB peak, `memory_limit` |
| CPU limit 2 s | killed at 1998 ms CPU (2969 ms with SIGXCPU ignored: hard limit) |
| Wall timeout 3 s | killed at 3.34 s |
| Cancel | ~1.5 s from request to removal |

## 7. Limitations

1. **No gVisor on this host.** Installing it needs sudo and owner approval: the `runsc` binary plus a `runtimes` entry in `/etc/docker/daemon.json` and a daemon restart. Until then untrusted plugins are refused. Hardened runc shares the host kernel.
2. **The launcher mounts the raw Docker socket read-write (SR-09).** A compromised launcher means host root.
   - **Mitigations:** it has its own container (hardened anchor, no ports, internal network only); it builds and asserts every config itself; it is token-authenticated; and it allows only one image.
   - **Why no filtering proxy:** a filtering socket proxy would not constrain the create body, so it adds little. The real fix is rootless Docker or gVisor.
3. **The audit hook is defense in depth only.** A plugin can close its own violation channel (SR-06 remainder). It cannot forge the supervisor's line or the measured resources.
4. **`RLIMIT_NPROC` is not set:** without user namespaces it counts host-wide per uid. The cgroup `PidsLimit` is the control.
5. **No AppArmor profile of our own:** `docker-default` applies.
6. **Sandbox plugins are stdlib-only.** No third-party wheels; native extensions are rejected at unpack.
7. **Sandbox versions with `approval_required=true` are always refused:** the engine passes no step approval.
8. **Import validation cannot run tests yet** (`app.state.sandbox_runner` is not set in the API process), so it fails closed.
9. **`timings.remove_ms` is lost.** It is computed after the result is built; this is a minor bug.

## 8. Enabling the sandbox (deployment, needs approval)

See `PHASE_3_DEPLOYMENT_RUNBOOK.md` section "Sandbox (optional, separate approval)". In short:
1. Build `aureon-sandbox` and pin it by digest in `SANDBOX_IMAGE`.
2. Set `SANDBOX_LAUNCHER_TOKEN` (≥ 32 random characters) and `DOCKER_SOCKET_GID`.
3. Add `sandbox` to `COMPOSE_PROFILES`.
4. Set `SANDBOX_ENABLED=true`.

Nothing in this phase enables it.
