# Phase 3: implementation report

Phase 3 is the Aureon secure Python runtime, sandbox and workflow engine. **It is implemented and integrated, but not deployed.** Nothing has been pushed or merged into `main` or `dev02`, no production migration was applied, and no draft or untrusted plugin was activated.

## 1. Branches and commits

**Backend:** `feat/phase3-runtime` in worktree `/home/svskhd8/work/aureon-phase3`, based on `main` 9d1edb2 (PR #88, migration 0044). The first-parent history, oldest first:

| Commit | What |
|---|---|
| 76b94db | Foundation: migration 0045, models, shared contracts (`PHASE_3_CONTRACTS.md`), the policy, sandbox-protocol and python-only skeletons |
| 9a4ef48 | Drop the `sandbox_artifact` CHECK, which broke the plugin test kit |
| 34126a2 | Merge A: sandbox (supervisor, launcher service, image, seccomp, executor branch) |
| 872122b | `jsonschema` dependency |
| f0aed39 | Merge B+C: DAG engine, leases and fencing, ledger, recovery, demos |
| 63e19a1 | Merge D+E: unified policy, lifecycle and approvals, closure lock, RE2, python-only hooks |
| abca9c8 | Integration: the artifact is verified before the policy check, plus granted secrets, google-re2 and the approval registration |
| 7caffee | Merge F: runtime API, observability, retention |
| c1e894b | Integration: the recorded closure checksum becomes code-only; closure gates in CI; seccomp in the app image |
| d5464f5 | Integration: the unused reserved revisions 0046/0048 removed |
| 6f29300 | Integration: Phase 1/2 guard tests updated for the Phase 3 surface |
| ce7b24b | Independent security review: findings and reproduction tests |
| 3437a7b | SR-01 fix |
| c3ef689 | SR-07, SR-10, SR-13 fixes; closure caching (startup back to near baseline) |
| be06ff6 | SR-06 fix |
| b112deb | SR-08 partial fix |
| ee1db6a | Merge of the engine wiring: compile-stage policy, pinned checksums, stop-scope gate, revocation; SR-02/03/04/05/11 |
| 7c19161 | Merge of the engine wiring notes |
| 71f2566 | The executor authorizes the stop target itself |
| *(this commit)* | Phase 3 deliverable documents |

The workstream branches (`p3/sandbox`, `p3/engine`, `p3/policy`, `p3/api`, `p3/wire`, `p3/review`) are kept locally for audit.

**Frontend:** `feat/phase3-runtime-workspace` in `/home/svskhd8/work/astra-phase3`, based on `dev02` 16287a8:

| Commit | What |
|---|---|
| 353696c | Runtime workspace: run list and history, step DAG, live status, step panel, controls |
| 8c074f2 | Types generated from the integrated backend spec; budget pairing; idempotent retries |

**Size:**
- Backend: 116 files, +28 276 / −271. That is 57 app files (+14 610), 39 test files (+9 076), and the docs.
- Frontend: 18 runtime source files (+2 620), plus the regenerated OpenAPI and schema.

## 2. Migrations

| Revision | Content |
|---|---|
| 0045 | `orch.tasks`: `engine`, `max_parallel`, `budget`/`budget_used`, `python_only`, `plan_sha256`, `cancel_reason`. `orch.task_steps`: the graph columns, leases (`lease_owner`, `locked_until`, `fence`, `heartbeat_at`), checkpoints, `uncertain` status, `max_attempts` ≤ 10. `orch.workflow_versions`: v2 `plan`. `orch.side_effects` ledger (no DELETE grant). `plugins.plugin_versions`: `pending_approval`, `stop`, closure/artifact/lockfile checksums, `sandbox_image`, `policy`, `approval_request_id`; the immutability trigger is updated. `plugins.artifacts` (immutable, ≤ 2 MiB). `plugins.executions`: `cancelled`, isolation and resource accounting. |
| 0047 | `plugins.lifecycle_requests` (idempotent lifecycle and import requests) |
| 0049 | `orch.control_requests` (runtime API idempotency); retention indexes |

The chain is 0044 → 0045 → 0047 → 0049. Every revision has a downgrade: new enum values are mapped back, and the CHECK constraints with doubled names from 0036 are restored.

## 3. What was built, by workstream

| Workstream | Deliverable | Detail |
|---|---|---|
| A: sandbox | Per-run hardened container; launcher as the only holder of the Docker socket; supervisor as PID 1; custom seccomp; isolation levels | `PHASE_3_SANDBOX_ARCHITECTURE.md` |
| B+C: engine and reliability | DAG, parallel, conditional, fan-out/fan-in, bounded foreach, budgets, deadlines; leases, fencing, heartbeats, checkpoints, ledger, recovery, partial retry, cancellation | `PHASE_3_WORKFLOW_ENGINE.md` |
| D: lifecycle | Draft → Validated → Pending approval → Approved → Active → Disabled → Deprecated → Revoked. Activation needs validation and an executed `plugin.version` approval. Versions are immutable. Closure, artifact and lockfile checksums. Revocation semantics. | `phase3-notes/policy.md` |
| E: unified policy | `resolve_policy`: filesystem, network, secrets, CPU/memory/duration, side effects (task-scoped `stop`), approvals, trust, ownership, integrity. RE2 for regexes. Python-only enforced at runtime at every model entry point. | `PHASE_3_SECURITY_REPORT.md` §3 |
| F: observability | Runtime API (`/api/v1/runtime`); execution accounting (unknown = NULL); derived sandbox trace events; observatory additions; retention job (off by default) | `phase3-notes/api.md` |
| G: Astra | Runtime workspace on real data; generated types; controls with idempotency keys | `astra-phase3/src/features/runtime/HANDOVER.md` |
| H: demos | A parallel products, B conditional flights, C trading research, D real failure and recovery, E sandbox security; all deterministic, zero tokens | `PHASE_3_TEST_REPORT.md` |
| Integration (lead) | Cross-workstream wiring, closure redesign, startup performance, migration chain cleanup, guard-test updates, review fixes | this report |
| T: independent review | 13 findings with reproduction tests | `PHASE_3_SECURITY_REPORT.md` |

## 4. Integration problems found and fixed by the lead

1. **Every sandbox run was refused after the D+E merge.** The executor never passed `integrity_ok`. The artifact is now verified before the policy check (abca9c8).
2. **The closure lock went stale with every `contract.py` edit (SR-12).** On top of that, the recorded checksum included third-party versions and is immutable in the database: an image rebuild that resolved a newer pydantic would have disabled every built-in for good, with no recovery path. The recorded value is now code-only, and dependency drift is reported, not refused (c1e894b).
3. **Startup regression.** Catalogue sync doubled (cold 1.1 s → 2.6 s), which pushed app startup past the 5 s test lifespan limit under load and made the runtime API database tests fail. Caching `compute_closure` and the distribution lookups brought it back to cold 1.8 s / warm 0.7 s, against a baseline of 1.1 s / 0.6 s (c3ef689).
4. **Five Phase 1/2 guard tests asserted pre-Phase-3 facts.** All five pass on baseline. The sandbox launcher's socket exception is pinned tightly rather than loosened (6f29300).
5. **The migration chain had two no-op revisions.** They were removed and the round trip was re-verified (d5464f5).

## 5. Resource measurements (this host)

- **Host:** 4 CPUs, 13.9 GB RAM (about 9 GB available), `/` at 83% (33 GB free).
- **Docker disk:** reviewed, nothing deleted. Build cache 44.6 GB (18.8 GB reclaimable), images 51.9 GB (25 GB reclaimable).
- **Sandbox:**
  - image 171.7 MB;
  - warm run 303–409 ms, cold about 1.2 s;
  - the memory limit stops at its cap (96.8 MB at 96 MB);
  - the CPU limit kills at 1998 ms of a 2 s budget;
  - the wall timeout of 3 s kills at 3.34 s;
  - cancel about 1.5 s.
- **Engine:**
  - three 1 s parallel steps finish in 1.04 s;
  - recovery after SIGKILL 20.3 s, SIGSTOP 19.2 s, container kill 20.1 s (15 s lease);
  - SIGTERM releases the lease in 6.1 s.
- **Load during development:** it peaked at 9.1 when three agents' suites overlapped. Production containers stayed healthy throughout.

## 6. Deployment readiness

**Ready for an approved, staged deployment**, following `PHASE_3_DEPLOYMENT_RUNBOOK.md` (backups, rollback image, stages, validation, rollback). All regression suites are green (`PHASE_3_TEST_REPORT.md`). Before deploying, a migration rehearsal on a restored production dump is recommended.

The sandbox stays off until gVisor is installed and the owner approves enabling it.

## 7. Outstanding

See `PHASE_4_HANDOVER.md` §3: gVisor (sudo), TD-07 (sudo), the closure coupling to `contract.py`, graph-step approvals, a secret broker and egress proxy, SR-09's residual (socket access; gVisor runbook `PHASE_3_GVISOR_RUNBOOK.md`), the budget wall-time counter, and a browser check of the Astra workspace.
