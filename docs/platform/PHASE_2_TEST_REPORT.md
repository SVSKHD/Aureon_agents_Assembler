# Phase 2 test report

Everything below was run **locally**, against throwaway Postgres 17 and Redis 7.4 containers. No
production database, service or credential was used. "Production validation" has not happened:
Phase 2 is not deployed.

## 1. Reference runner (TD-08)

`scripts/ops/test-baseline.sh all` builds `scripts/ops/test-baseline.Dockerfile` (Python 3.12,
ffmpeg, PostgreSQL 17 client), mounts the checkout read-only, and runs on an internal Docker
network with no internet and no published ports. The unit suite runs without `TEST_*` variables,
as per-PR CI does. Root causes of the 19 earlier failures are in `docs/ops/test-baseline.md`.

## 2. Full suites: Phase 2 against the Phase 1 baseline

| Suite | Phase 1 baseline (b580a0e + TD-08 fixes, branch `fix/phase2-test-baseline`) | Phase 2 final (`feat/phase2-plugin-registry` 89722a7) |
|---|---|---|
| Unit `-m "not db"` | 1909 passed, 6 skipped, **0 failed** | **2297 passed, 6 skipped, 0 failed** (10m10s) |
| DB `-m db` | 583 passed, 0 skipped, **0 failed** | **667 passed, 0 skipped, 0 failed** (37m37s) |

**There are no new failures, so no failure was classified as existing debt.** The 6 unit skips
are the same environment skips as on the baseline: 2 need a DB URL, 3 need Redis, 1 needs the
docker CLI.

Earlier runs during integration, for traceability:
- On the merged tree, with the old host venv and `TEST_*` set, `test_health.py::test_readiness_reports_each_failure`
  failed. It was reproduced on the Phase 1 base b580a0e, so it is environment-dependent, not a
  Phase 2 regression. It was fixed in the TD-08 branch.
- In one interim container run, `test_plugins_catalogue_doc.py` failed because the doc it
  compares was moved while the run was reading the checkout. The final run is clean.

## 3. Phase 2 tests (counts collected at HEAD)

| File | Tests | Covers |
|---|---|---|
| `test_plugins_library_unit.py` | 287 | every built-in: contract validity, stable checksum, schema round-trip, sample run, determinism; CSV/Excel/JSON parsing and refusals (zip bombs, DTD/ENTITY, macros, formulas not evaluated), CSV/Excel injection prefixing, regex guard, epoch-unit ambiguity, wrapped indicator/strategy outputs equal to direct calls, AST ban on `app.ai`, network, subprocess, pickle, yaml, importlib, eval/exec/open |
| `test_plugins_runtime_unit.py` | 29 | redaction, ref parsing, discovery rules, error-code mapping, timeout clamp |
| `test_plugins_registry_db.py` | 8 | idempotent sync; 10 concurrent syncs → one row per version; checksum conflict refused without mutation; immutability trigger; lifecycle moves; revoked readable but never eligible |
| `test_plugins_executor_db.py` | 16 | validation errors, input/output size limits, timeout, idempotent replay, concurrent same key, ref security (other user, other correlation, malformed, paths, URLs), secrets absent from stored JSON, retention purge |
| `test_plugins_orch_db.py` | 28 | plugin steps through `run_once`; complete trace (started/finished events, correlation, execution ids, parent links) re-read through a fresh engine; worker death before, during and after execution; Freefall tasks unchanged |
| `test_plugins_api_db.py` | 4 | user / admin / other-user access, CSRF, signed-out 401, typed OpenAPI |
| `test_plugins_catalogue_db.py` | 4 | real 49-spec catalogue sync (41 active / 8 draft); CSV → stats → artifact run under `forbid_model_calls` |
| `test_plugins_catalogue_doc.py` | 1 | the generated catalogue doc is current |
| `test_plugins_demos_db.py` | 5 | demos A/B/B′/C over HTTP + `run_once` with zero model calls; expected results computed independently; trace completeness; artifact ownership; cross-workflow reuse; idempotent re-run |
| `test_plugins_demos_unit.py` | 13 | demo definitions: step cap, exact pins, refs only to earlier steps, report-script URL guard |
| `test_plugins_review_{unit,db,api_db}.py` | 27 + 6 + 6 | regression tests for every review finding (each failed before its fix): U+0000 output, finish failure, late finish, error-message redaction, URL/credential redaction, caller-scoped reuse, live python-only, concurrent run start, builtin-only eligibility, grants, admin-only actor, OpenAPI names and enum literals, refused model calls counted, running excluded from ratios |
| `test_ai_attribution_unit.py` | 31 | attribution from trace context, purposes per call site, provider mapping, unknown tokens/cost, CLI envelope parsing, CLI not budgeted, `forbid_model_calls` counts swallowed attempts |
| `test_ai_attribution_db.py` | 6 | real `ai.usage` rows per provider, CLI review row, `ai_usage_for` per execution/run/correlation |
| `test_v161_deploy_scripts.py` (`ci_gate`) | 9 | TD-07 gate: pass, fail, pending, missing, API error, re-run newest wins, cache, override file |
| `test_db_roles.py` | 10 | roles.sql covers `plugins`; app role can purge executions but never delete registry rows |

**Total new Phase 2 tests: 480**, all included in the full-suite totals above.

## 4. Security tests (all passing in the final run)

| Area | Evidence |
|---|---|
| Schema validation (inputs, outputs, configs; `extra=forbid`) | executor_db, library_unit |
| Authorization: owner scoping, admin-only lifecycle and workflow versions, CSRF, 404 not 403 | api_db, review_api_db, `test_route_auth.py` |
| Version integrity: immutable rows, checksum conflict, executor checksum mismatch | registry_db, runtime_unit |
| Dependency metadata validation | library_unit (contract and provenance), registry_db |
| Input size limits and bounded tables/cells | executor_db, library_unit |
| Eligibility and revocation | registry_db, review_unit |
| Secret redaction: keys, token patterns, URL credentials, error messages | executor_db, review_unit, review_db |
| Audit logging of lifecycle changes | registry_db |
| Path traversal and URL refs refused | executor_db (ref security) |
| Unsafe deserialization banned (pickle, yaml, eval, exec, importlib) | library_unit (AST test) |
| Malicious CSV/Excel (formula injection, zip bombs, DTD/ENTITY, macros) | library_unit |
| Unauthorized lifecycle change | api_db (user → 403, CSRF missing → 403) |

## 5. Migrations

| Check | Result |
|---|---|
| Fresh DB `alembic upgrade head` (0001 → 0043) | pass |
| `alembic check` (models vs DB) | only the pre-existing `trading.instruments` index drift, no Phase 2 drift |
| Downgrade 0043 → 0040, then upgrade again | pass; `plugins` schema, `ai.usage.purpose/provider` and `orch.task_events.event_uuid` all removed on downgrade, then restored |
| Immutability triggers | lifecycle update OK; checksum change → ERROR; un-revoke → ERROR; delete → ERROR |
| **Rollback compatibility**: Phase 1 code (b580a0e) on the 0043 schema | **96/96 passed** (`test_ai_db`, `test_ai_workspace_db`, `test_approval_engine_db`, `test_orchestrator_tasks{,_api}_db`, `test_backtest_leases_db`, `test_research_db`) |
| `test_migrations_rollback.py` | included in the DB suite (pass) |

## 6. Frontend (`feat/phase2-contracts` 411f292, Node 22 `node:22-bookworm`)

| Check | Phase 1 | Phase 2 |
|---|---|---|
| vitest | 236/236 | **275/275** (47 files) |
| `vue-tsc -b` | clean | clean |
| OpenAPI paths | 341 | 360 (+19, 0 removed). No existing path's schema changed relative to the pre-Phase-2 spec. |

## 7. Static checks

`ruff check`, `ruff format --check` (app, tests, scripts, alembic) and `mypy app` (325 files) are
clean. Shellcheck is clean on `test-baseline.sh` and `deploy-poll.sh`.

## 8. Not validated

- Production deploy, production migration, and real provider calls. AI attribution tests use
  fake transports; the Claude CLI envelope is parsed from its documented shape and was not run.
- Load and performance beyond spot timings (200k-row CSV parse ≈ 3 s; weighted score ≈ 2.3 s).
