# Phase 4 test report: Dynamic AI Agent Builder

> **Renumbered 2026-12-25:** Learning Studio (PR #95) merged migration `0051` into `main` first, so the builder migration is now **`0052`** (down_revision `0051`; budget CHECK keeps `learning`; `roles.sql` lists `learning` and `builder`). Commit-table and test-history rows below that say 0051 describe the branch before that renumbering.

All results below are **local** runs on this host, against throwaway Postgres 17 and Redis 7
containers on `127.0.0.1:55540` and `127.0.0.1:56540`. Nothing ran in production.

| Dimension | What was used |
|---|---|
| AI provider | **Mock only.** A controlled fake (`tests/fake_claude.py` and the builder fake) behind the real `ClaudeGateway`/`BuilderAi`. No real provider call was made: the Anthropic credential is rejected. |
| Generated code | **Static only.** It is parsed and validated, and never executed or imported. Executable sandbox tests are **blocked** (gVisor not installed). No test claims an executable pass. |
| Environment | **Local, not production.** Production approval-flow and cross-user checks are deployment-runbook steps (not run). |

## 1. Builder test suites

Backend: 324 new tests in 14 files, plus 1 new role test.

| File | Tests | Kind |
|---|---|---|
| `test_builder_resolver_unit.py` | 30 | Unit (A) |
| `test_builder_resolver_db.py` | 12 | DB (A): demos A, D, E, G, mapping scope |
| `test_builder_composer_unit.py` | 24 | Unit (B) |
| `test_builder_composer_db.py` | 25 | DB (B): compose, design with the fake, edits, policy refusals |
| `test_builder_generator_unit.py` | 26 | Unit (C): spec, prompt ⊆ static allowlist, package assembly |
| `test_builder_static_unit.py` | 120 | Unit (D): 12 checks, bypass attempts, positive controls |
| `test_builder_lifecycle_db.py` | 22 | DB (E): approval binding, drift, forged rows, stages |
| `test_builder_ai_unit.py` / `test_builder_ai_db.py` | 24 / 6 | F: gate order, attribution, budget, AI-off, attempts |
| `test_builder_migration_db.py` | 2 | 0051 upgrade, downgrade-keep, re-upgrade (md5-identical), triggers, policies, empty drop |
| `test_builder_api_db.py` | 8 | HTTP demos A, B, AI-designed, C, D, E, G, F as the real app |
| `test_builder_audit_static.py` / `_db.py` / `_roles_db.py` | 6 / 18 / 1 | Independent review H (attacks; F1 as the app role) |
| `test_db_roles.py::test_app_role_builder_grants` | 1 | The real `roles.sql`: builder grants, the one-column link |

**Results at `3f53699`** (after the security fixes):

| Run | Result |
|---|---|
| Unit: static, audit static, generator, resolver | **182 passed** |
| Audit DB, audit roles, migration, `test_db_roles` | **32 passed** (248 s) |
| All other builder files, plus `test_route_auth`, `test_ui_manifest`, `test_prod_integration_unit`, `test_policy_closure` | 364 passed, 2 failed, 1 error on the first run. Both failures were tests that asserted the pre-fix behaviour (a slug id; global mappings): updated, now **34 passed** (resolver and lifecycle DB). The error was demo A fixture setup on the first run; the rerun of `test_builder_api_db.py` gave **8 passed**. |
| `ruff check`, `ruff format --check` (builder, tests, migration) | clean |
| `mypy app/builder` | no issues (13 files) |
| `python -m app.plugins.closure --check` | exit 0: no built-in closure changed |

Before the security review, at `3aafa8c`: the builder suite gave 308 passed (H's baseline run),
and the audit files gave 11 failed, 14 passed. Those 11 failures were exactly findings F1–F6.
After the fixes, all 25 audit tests pass.

## 2. Full backend regression (Phase 1–3 still working)

3,983 tests collected, against 3,658 on baseline `c9c6beb` (+325: 324 builder tests and 1
role test). Each pass ran in three chunks of about 1,330 tests, one chunk at a time, under
`nice -n 15`, in a worktree pinned to one commit.

### 2.1 Final pass at `49a2b4b` (the branch head for code)

| Chunk | Passed | Failed | Errors | Skipped | Time |
|---|---|---|---|---|---|
| 1 | 1,330 | 0 | 0 | 1 | 29 min 37 s |
| 2 | 1,239 | 0 | 0 | 90 | 26 min 39 s |
| 3 | 1,294 | 0 | 0 | 29 | 15 min 30 s |
| **Total** | **3,863** | **0** | **0** | **120** | |

All 120 skips are environmental, and no skip or xfail marker was added in Phase 4:

| Count | Reason |
|---|---|
| 88 | ffmpeg/ffprobe not installed on this host (music tests) |
| 29 | `SANDBOX_TEST_DOCKER=1` not set: the opt-in Docker sandbox tests. They stay off because untrusted execution is disabled and gVisor is absent. |
| 2 | shellcheck not installed |
| 1 | The host `pg_dump` 16 is older than the test server (17) |

### 2.2 Earlier pass, and what it found (kept as evidence)

| Chunk | Commit | Result | Outcome |
|---|---|---|---|
| 1 | `3f53699` | 1,287 passed, 4 failed, 39 errors | All 43 were `LifespanManager` startup timeouts (5 s) during one stretch when the host load average was about 5.8 on 4 cores. All 43 **passed on rerun** at the same commit (load about 2). App startup time is unchanged: median 0.72 s baseline vs 0.74 s feature (5 runs each). Classified as load-induced, not a code failure. |
| 2 | `3f53699` | 1,238 passed, **1 failed**, 90 skipped | **A real regression from Phase 4.** `test_lifecycle_api_db::test_full_lifecycle_through_the_approval_gate` failed because 0051 inserted a strict `plugin.version` policy, which changed Phase 3 import approvals. Fixed in `246be00`: 0051 adds only the `builder.workflow` policy. |
| 3 | `246be00` | 1,294 passed, 29 skipped | Clean |
| Targeted rerun at `246be00` (18 files on policies, migrations and roles) | | 271 passed, **1 failed** | **A real regression from Phase 4.** `test_db_integration::test_migrations_upgrade_downgrade_leave_existing_tables` failed when builder rows were present: the 0051 rollback keep moved the tables with their foreign keys, so the kept `requirement_mappings` pinned `orch.workflows` and blocked a further downgrade. Fixed in `654b883` (the keep records and drops the external keys and restores them on upgrade). After the fix: 51 passed (approval engine, audit roles, builder lifecycle and migration, db integration, both Phase 3 rollback suites). |

Both regressions were caused by Phase 4 and fixed in Phase 4. Neither was classified as
pre-existing.

## 3. Frontend (Astra)

Under `node:22` in Docker. The host's Node 26 fails 28 baseline tests (a localStorage conflict),
which is a pre-existing environment issue.

| Run | Result |
|---|---|
| Baseline `dev02` `5135878` | 470 passed |
| Feature `bdc8818` (G) | 538 passed in 65 files; `vue-tsc` clean; `vite build` OK |
| Feature `f000054` (final; rerun) | **538 passed (65 files)**, `vue-tsc -b` clean, `vite build` OK (built in 12.8 s) |

## 4. Real-stack browser check (local, not production)

* **Setup.**
  * Feature API (`uvicorn --factory app.main:app_factory`) on `127.0.0.1:18000`, with
    `BUILDER_ENABLED=true` and `BUILDER_AI_ENABLED=false`.
  * Scratch DB `spasta_ui`: migrated to 0051, with the real catalogue, the demo workflows, and
    local users.
  * Vite dev server (`node:22`, `VITE_ADAPTER=aureon`, proxy to `:18000`).
  * Chromium (Playwright 1.63, existing browser build).
* **Every `/api/v1/builder` call returned 2xx:** status, requirements list and create, usage.
  The console errors seen came from non-builder panels on this bare local setup (401 before
  login, plus 503/403/404 from services that are not configured locally).
* **Demo A:** "AI needed: no — reuse demo.products_parallel" with the vocabulary explanation;
  matched workflows with scores and pins.
* **Demo D:** a capability gap `text.classify.sentiment`, "blocked: AI is off for this request",
  "Design with AI" disabled with the reason, and "Write the specification (no AI)" offered.
* **AI use pane:** creation vs execution, with zeros that come from the API. The status bar shows
  "spent unknown" because the price is unknown, not $0.
* **Keyboard.**
  * Builder tabs: ArrowRight cycles through all six and wraps; Home and End work; selection
    follows focus.
  * Tab moves into the panel. Ctrl+Enter in the requirement box resolves it.
  * Escape closes the dialog when it was opened from the menu. When it was opened by a deep link
    (`?view=builder`, and the pre-existing `?view=runtime`), the first Escape is ignored and the
    second closes it.
* **Screen reader:** not tested (blocker B-10).
* **Screenshots:** ASTRA-FRONTEND `docs/phase4-screenshots/live-{desktop,mobile}-*.jpg`
  (desktop 1440×900 @2x; iPhone 13).

## 5. Migration

The `0051` upgrade, then a downgrade with data (tables moved to `aureon_rollback_kept`, md5 of
all 6 tables recorded), then a re-upgrade. The restored tables were identical, the triggers
active, and the keep schema removed.

Also checked:
* an empty database drops cleanly;
* the `ai.usage` budget check is restored on downgrade (`NOT VALID` when builder rows exist);
* the Phase 3 rollback test (`test_migrations_rollback_keep_db`) passes with head 0051.

## 6. What was not tested, and why

| Not tested | Why |
|---|---|
| Real model calls (any provider) | Anthropic credential rejected; no provider switch; no new credential (by instruction) |
| Executing generated plugins (unit, negative, security tests in the sandbox) | gVisor is not installed; the sandbox launcher and untrusted execution are disabled (by instruction) |
| Production approval flow, cross-user retrieval, deployment | Nothing deployed (by instruction) |
| Screen reader | No assistive-technology run available here |
