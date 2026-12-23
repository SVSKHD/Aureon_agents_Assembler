# Phase 3: test report

All results come from this host on 2026-12-23:
- 4 CPUs, Docker 29.9.2 with runc, kernel 6.8.
- Throwaway `postgres:17` and `redis:7-alpine` containers on loopback ports 555xx/565xx.
- Every run used `nice -n 15` and no xdist.
- No production container or database was used.

## 1. Lead regression on the integration head

Backend code at `71f2566`. The commits after it change documentation only.

| Suite | Command | Result |
|---|---|---|
| Backend unit | `pytest -m "not db"` | **2607 passed, 0 failed**, 89 skipped, 1 xfailed (SR-08 thread gap, strict). 10 min 47 s |
| Backend DB (PG17) | `pytest -m db` (fresh database) | **755 passed, 0 failed**, 28 skipped. 46 min 31 s |
| Sandbox containment (real containers) | `SANDBOX_TEST_DOCKER=1 pytest tests/test_sandbox_unit.py tests/test_sandbox_docker.py tests/test_security_review_sandbox_docker.py` | **123 passed**, 1 xfailed (SR-06c, strict). No container left behind |
| Sandbox executor end to end (PG17 + Docker) | `SANDBOX_TEST_DOCKER=1 pytest tests/test_sandbox_executor_db.py` | **10 passed** |
| Frontend (Node 22) | `npm run build`: `vue-tsc -b` + `vitest run` + `vite build` | **58 files, 436/436 passed**; typecheck clean; build OK |
| Lint | ruff 0.17.8 `check` + `format --check` on app, tests and alembic | clean |
| Closure gates | `python -m app.plugins.closure --check` and `--check-distributions` | pass |
| Migrations | fresh PG17: `upgrade head`, `downgrade 0044`, `upgrade head` | pass; chain 0044→0045→0047→0049 |
| OpenAPI | `scripts/export_openapi.py` against the frontend's `src/api/openapi.json` | identical |

**Skipped tests:**
- **DB suite:** tests that need ffmpeg (not installed) or `SANDBOX_TEST_DOCKER` (run separately above), and the existing environment-gated tests.
- **Unit suite:** environment-gated as on baseline.

**xfails:** each documents a finding that is still open (`PHASE_3_SECURITY_REPORT.md`), and each is strict, so it fails the suite as soon as the finding is fixed.

## 2. Regressions found during integration and fixed

| Failure | Cause | On baseline 9d1edb2 | Fix |
|---|---|---|---|
| 4 sandbox executor DB tests | Fixtures stored imported versions without an executed approval, which the D+E policy requires | n/a (new tests) | The fixture stores a real executed `plugin.version` approval |
| Every sandbox run refused | The executor never passed `integrity_ok` to `resolve_policy` | n/a | The artifact is verified before the policy check |
| `test_openapi_names_are_unique_and_enums_are_typed` | New `cancelled` execution status | pass | Test updated (intended contract change) |
| Closure `--check` failing for all 45 built-ins (SR-12) | A `contract.py` change after the lock was written | n/a | Lock regenerated; the recorded value made code-only |
| 5 Phase 1/2 guard tests (compose ×3, route auth, worker liveness, MT5 scan, migrate classify) | They asserted pre-Phase-3 facts | **all pass** | Updated, with the sandbox socket exception pinned tightly |
| 9–10 `test_runtime_api_db` startup timeouts | Catalogue sync doubled, so app startup exceeded the 5 s lifespan limit | pass (fast sync) | Closure computation cached (cold 1.8 s, warm 0.7 s) |
| `test_graph_run_detail_matches_durable_rows` | SR-10 hides fences and worker ids from owners | n/a | Test checks the owner view and the admin view |

## 3. Demos (all deterministic, zero tokens)

| Demo | Test | Result |
|---|---|---|
| A: parallel products | `tests/test_graph_demos_db.py` | pass. 4-step level with `max_parallel` 3; values match an independent calculation |
| B: conditional flights | same | pass. Branch sets checked under each filter |
| C: trading research (no live trading, broker, scraping or full backtest) | same | pass. Candles, indicators and structure; the research branch is skipped for an invalid series; one ledger row per artifact |
| D: failure and recovery | `tests/test_recovery_demo_d.py` | 4/4 pass. Real SIGKILL 20.3 s, SIGSTOP takeover 19.2 s (late result discarded), SIGTERM release 6.1 s, `docker kill` of a worker container 20.1 s. No duplicate side effects |
| E: sandbox security | `tests/test_sandbox_docker.py`, `tests/test_security_review_sandbox_docker.py`, `tests/test_sandbox_executor_db.py` | pass (see the table below) |

Every graph demo runs under `forbid_model_calls()`: no `ai.usage` row is written and `budget_used.ai_calls == 0`.

**Demo E, the hostile workloads and their outcomes:**

| Workload | Outcome |
|---|---|
| Filesystem: `/etc/shadow`, host paths, writing outside `/tmp`, chdir bypass | `policy_violation` |
| Network: sockets and DNS | `policy_violation`; ENETUNREACH at the kernel |
| Secrets: only granted names, on stdin | none in env |
| Memory bomb, plain or forked | `memory_limit` |
| CPU spin, even with SIGXCPU ignored | `cpu_limit` |
| Infinite loop or sleep | `wall_timeout` |
| subprocess, exec, ctypes | `policy_violation` |
| Fork bomb, setsid escape | `pids_limit` |
| Oversized output | `output_too_large` |
| tmpfs fill | `disk_quota` |
| Modified artifact | `integrity_mismatch`; no container started |
| Insufficient isolation for an untrusted plugin | refused |
| Forged result line through `/proc/1/fd/1` | blocked (PID 1 is not dumpable) |
| Unauthorized AI call inside a python-only step | `python_only_model_call` |

## 4. Workstream test totals, as reported at their hand-backs

| Workstream | New tests |
|---|---|
| A: sandbox | 102 unit, 19 Docker, 10 executor DB |
| B+C: engine | 52 conditions, 40 compiler, 20 engine DB, 1 smoke, 11 ledger, 5 fencing, 6 demos, 4 recovery |
| D+E: policy | 128 |
| F: API and observability | 25 |
| Wiring | 17 unit plus `test_wire_db.py` |
| Security review | 13 findings, reproduced in `tests/test_security_review_{unit,db,sandbox_docker}.py` |
| G: Astra | 115 runtime tests, within the 436 total |

The lead's integrated run in section 1 supersedes these per-branch numbers.

## 5. Not covered (documented)

- **Production-like migration rehearsal:** not yet run on a restored production dump with the real roles (runbook §1.4).
- **Browser check:** the Astra workspace has not been viewed against a deployed backend (deploy Stage 2).
- **gVisor (`runsc`) path:** not testable here, because it is not installed.
- **TD-07:** the server-side CI gate needs sudo.
