# 07 — Security & sandbox architecture

**No AI-generated Python executes anywhere until this design is implemented and accepted (Phase 3).**

## 1. Current isolation (VERIFIED 2026-12-22)
* Host: kernel 6.8.0-151, 4 vCPU, 13 GB RAM, cgroup v2 (systemd), Docker 29.9.2, runtime **runc only**, AppArmor +
  default seccomp, **no userns-remap**; no gVisor/nsjail/bwrap/firejail/sysbox/podman installed;
  `apparmor_restrict_unprivileged_userns=1`; `/dev/kvm` present (kvm_amd).
* `aureon-docker-proxy` (tecnativa 0.3.0, `compose.yaml:377-416`): CONTAINERS=1 GET only (POST/EXEC/IMAGES… = 0),
  socket `:ro`, internal network joined by api only. It **cannot create containers**. Note: GET container JSON exposes
  every container's env (comment in compose).
* Hardened anchor (`compose.yaml:8-12`): `no-new-privileges`, `cap_drop: ALL`, `read_only`.
* Coding worker (`compose.yaml:323-355`): uid 10001, 2 CPU / 3 GB, tmpfs; `env_file: .env` (**all secrets in env**);
  `compose.override.yaml` adds `spasta-db` network → code under test can reach Postgres (**risk R1**). Test
  subprocesses get `scrubbed_env` (`agents/coding/commands.py:72-91`) — process-level only.
* Every worker uses `env_file: .env` → no secret broker (**risk R2**).

## 2. Options compared
| Option | Isolation | Available now | Ops cost | Verdict |
|---|---|---|---|---|
| Subprocess in an existing worker | process only; shares secrets/network | yes | none | **rejected** |
| Per-run Docker container (runc) + hardening | namespaces, seccomp, cgroups; shared kernel | yes | low | **Phase 3 baseline** |
| Same + gVisor `runsc` runtime | user-space kernel; syscall surface sharply reduced | install (apt, 1 binary + daemon.json runtime) | low–medium | **recommended upgrade** (enable when installed; same launcher) |
| Kata / Firecracker microVM | hardware VM (KVM present) | install, heavier | medium–high | later, if multi-tenant |
| nsjail / bwrap on host | namespaces | install + AppArmor profile | medium | no advantage over containers here |
| Sysbox / rootless Docker | userns | not installed | medium | not needed |
| Remote sandbox SaaS | strong | external | data leaves host | rejected for trading data |

## 3. Design (PROPOSED)
```
orchestrator worker ──(Redis/PG job, no docker access)──► sandbox-launcher (separate service)
                                                         │ only component with container-create rights
                                                         ▼ via its own restricted socket proxy (POST containers/create,start,wait,logs,delete on label aureon.sandbox=1, image allowlist)
                                                       sandbox container (one per run)
```
* **Launcher**: separate compose service on a dedicated internal network; talks to a second docker-socket-proxy
  instance (or a small purpose-built proxy) that permits only create/start/wait/logs/remove for the allowlisted
  sandbox image and enforces the label. API/orchestrator never get container-create rights. No privileged host
  execution, no raw docker socket in any app container.
* **Sandbox container**: image `aureon-sandbox:<digest>` (python:3.12-slim + vetted wheels, no compilers, no git/curl);
  `--network none` by default (net plugins: an egress proxy with per-plugin domain allowlist, reusing the SSRF rules of
  `app/music/fetch.py`); `--read-only`, tmpfs `/tmp` (size-capped), input mounted ro, output dir rw; non-root uid
  (≠10001); `cap_drop ALL`, `no-new-privileges`, custom seccomp (deny ptrace, mount, keyctl, bpf, unshare…);
  `--pids-limit 128`, `--cpus`, `--memory` (=memory-swap), wall-clock timeout enforced by launcher (kill + remove);
  **no env secrets**; if a plugin needs a credential it gets a short-lived, scope-limited token from the broker, never
  `.env`. Runtime `runsc` when available.
* **I/O contract**: launcher writes `input.json` (validated against plugin input schema), plugin writes `output.json`;
  launcher validates output schema and size; stdout/stderr capped and redacted; resource stats recorded as span attrs.

## 4. Secrets
Phase 3 introduces a minimal broker: per-plugin declared `secrets: [name]` (approved with the version) → launcher
fetches from `app_settings` (Fernet, VERIFIED `services/app_settings.py`) and passes via a tmpfs file, not env, only
for `io`/`write` plugins with approval. Fix R1 (drop `spasta-db` from coding worker override) and plan R2 (per-worker
env files) separately.

## 5. Generated-plugin validation pipeline
1. Package = `plugin.py`, `manifest.yaml` (PluginSpec fields), `tests/`, `requirements.txt` (pins + hashes).
2. Static: AST policy (deny `subprocess`, `os.system`, `ctypes`, `socket` unless net-permitted, `importlib` dynamic,
   `eval/exec`, file access outside workdir, any broker/trading SDK — reuse the AST bans from
   `tests/test_aureon_unit.py:332`), `ruff`, `bandit`, max LOC/complexity.
3. Dependencies: allowlist + `pip-audit`; wheels pre-built into a versioned sandbox image; no install at run time.
4. Tests: generated tests + platform contract tests (schema round-trip, determinism for `det`, timeout respect) run
   **in the sandbox**.
5. Human review in Approval Center: code diff, test report, requested permissions/resources → approve version.
6. Statuses `draft → validated → approved → revoked`; `(id, version)` immutable; content sha256 recorded.
7. **Revocation**: flag version revoked → compiler refuses, dispatcher refuses new steps, Observatory lists affected
   workflows. **Rollback**: workflow version pin to previous plugin version (new workflow version, approved).

## 6. Requirement checklist
No privileged host execution ✔ · No docker socket in app containers ✔ (launcher-only, filtered) · No production secrets
✔ (broker, per-plugin) · Network none/allowlist ✔ · Read-only FS ✔ · CPU/mem/pids limits ✔ · Timeouts ✔ · Dependency
validation ✔ · Static analysis ✔ · Automated tests ✔ · Versioned approval ✔ · Revocation ✔ · Rollback ✔.
Research plugins additionally: AST ban on order/broker APIs (no live trading).
