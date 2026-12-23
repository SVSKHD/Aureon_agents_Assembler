# Phase 3: deployment report (2026-12-23)

Phase 3 is deployed: backend first, then the Astra frontend. Untrusted plugins and the
sandbox launcher stay **off**. No Docker restart, no host package, no gVisor install, and
Phase 4 has not started.

## 1. Commits and schema

| | Before | Deployed |
|---|---|---|
| Backend `main` | `9d1edb2` | **`e3d7edf`** (PR #90; Phase 3 head `ecf9b1b`) |
| Frontend `dev02` | `16287a8` | **`7af2ca4`** (PR #137), release `7af2ca48a1e1` |
| Migration head | `0044` | **`0049`** (0044 → 0045 → 0047 → 0049, applied by the `migrate` one-shot in 1 s) |
| Plugin catalogue | 49 versions (41 active, 8 draft) | 54 (45 active, 9 draft); sync `inserted 5, unchanged 49, conflicts 0`; 45 closure checksums recorded |

Reconciliation before merging: `origin/main` and `origin/dev02` had not moved since Phase 2 and
its follow-ups (PR #88, PR #135). Draft PR #89 (Places) adds a migration with the same revision
id `0045`, down `0044`. It has not merged. It must renumber onto `0049` before it can merge:
branch protection requires an up-to-date branch, and its CI then fails on the duplicate id.

## 2. Backups and rehearsal

- **Backups:** `/mnt/spasta-data/backups/predeploy-phase3-20261223T094718Z/`. It holds:
  - `spasta-full.dump` and `spasta_migration.dump`;
  - `globals.sql`;
  - `www-spasta.tgz`;
  - `config/`: `.env`, `compose.override.yaml`, `ops.env`, the poller script, the frontend
    env files and builder unit, the deployed SHAs, images and containers.
- **Rollback image tags:**
  - `aureon-agentic:rollback-phase3` = `2c9b47c4d343`, the pre-deploy API image;
  - the same tag on `aureon-coding`, `aureon-music` and `aureon-imaging`.
- **Restore test:** the dump was restored into a throwaway PG17. It matches production exactly:
  - head 0044;
  - 148 tables, 49 plugin versions, 4 `orch.tasks`, 317 `ai.usage` rows, 33 executions.

  The www archive extracts byte-identical to `/srv/www/spasta` (`diff -rq` clean).
- **Rehearsal on the restored copy, with the production roles:**
  - **Upgrade as `aureon_migrator`:** 0044 → 0049 succeeded.
  - **As `aureon_app` (insert-only grants on the new request tables):**
    - startup sync gave 45 active, 9 draft, 45 closures;
    - the three v2 demos succeeded with 0 model calls, 0 tokens, 0 new `ai.usage` rows;
    - pause, resume, idempotent replay, cancel and retry all worked;
    - the lifecycle validate request worked;
    - a forced retention purge deleted 162 executions and 5 runs.
  - **Downgrade to 0044 with Phase 3 data present, then upgrade again:** succeeded. See the
    caveat in section 7.

## 3. Tests

| Suite | Where | Result |
|---|---|---|
| Backend unit | CI `test`, head `ecf9b1b` | 2636 passed, 0 failed, 95 skipped |
| Backend DB, PostgreSQL 17 | CI `db-test` (new on every PR), head `ecf9b1b` | **755 passed, 0 failed**, 28 skipped |
| Backend unit | local | 2639 passed, 0 failed, 92 skipped, **0 xfail** |
| Backend DB, PostgreSQL 17 | local, throwaway PG17 | 755 passed, 0 failed, 28 skipped. An earlier `-x` run stopped on one `TRUNCATE` deadlock in the test fixture (`test_approval_engine_db`). It did not recur in the full local run or in CI. |
| Sandbox, real containers | local, `SANDBOX_TEST_DOCKER=1` | 186 passed, no container left behind |
| Lint, closure `--check` / `--check-distributions`, OpenAPI export | CI and local | clean; the export is identical to the Astra copy |
| Frontend | CI `build` (vue-tsc, vitest, vite, Docker image) | passed; vitest 436/436 |

## 4. Production validation (backend)

- **Deploy:** `deploy.sh` reported `OK e3d7edf healthy and verified` at 11:04:26Z. All
  `aureon-*` containers came back healthy, and `aureon-sandbox-launcher` does not exist.
- **Trusted Python demos:** seven demos ran on the live orchestrator worker (four Phase 2
  sequential demos, three Phase 3 graph demos). All **succeeded**.
  - Every run is Python-only, with 0 tokens and 0 AI calls. Trace links are complete.
  - `ai.usage` rows stayed at 317 before and after.
  - Graph `budget_used`: `ai_calls 0`, with CPU measured on every step.
- **Recovery:**
  1. A graph run was started paused and held (15 steps pending).
  2. The `orchestrator-worker` was restarted.
  3. The run was resumed and succeeded, with exactly one execution per step (15/15) and one
     ledger entry.
- **Existing services, compared with a pre-deploy snapshot:**
  - **Scheduler:** every job keeps its previous status. Pre-existing failures are unchanged:
    `ai_daily_report`, `ai_weekly_review`, `dhan_reconcile`, and `dhan_auto_login`, which is
    still retrying on `dhan_refused`.
  - **AI budget:** month spend $0.011016 before and after.
  - **Logs:** no error-level entries since the deploy in API, scheduler, orchestrator,
    dhan-feed, market-live, music, imaging, research or coding.
  - **Untouched:** KRATOS, OpenSEO and private-ai containers were not restarted.

## 5. Browser testing

Screenshots (30, Chromium; desktop at 1440×900 @2x, mobile as iPhone 13) are in
`/mnt/spasta-data/backups/predeploy-phase3-20261223T094718Z/phase3-deploy-evidence/screenshots/`.

**Live production (`https://svskhd8.taila439d5.ts.net`)**, without signing in:
- desktop and mobile load the deployed bundle `index-CvuChRzm.js` with 0 page errors;
- `/api/v1/runtime/runs`, `/api/v1/plugins` and a runtime control return **401**;
- `/api/health` returns 200.

**Signed-in flows: production not yet covered.** Auto mode refused to create temporary test
accounts in the production database, and the owner's credentials are not used. So the
signed-in flows ran on:
- the **deployed backend image** (`aureon-agentic:dev`, revision `e3d7edf`);
- the **deployed frontend bundle** (`/srv/www/spasta/current`);
- the restored production database (rehearsal copy at 0049), with its rehearsal-only
  accounts.

| Check | Result |
|---|---|
| Run list (desktop, mobile) | pass: `d01`, `m01` |
| Run detail, dependency graph (8 levels from the compiled plan, "5 in parallel") | pass: `d02`, `d03`, `m02`, `m03` |
| Step panel: times, "unknown" peak memory, `rusage`, checkpoint, execution id | pass: `d04`, `m04` |
| Artifact refs and execution trace (68 events) | pass: `d05`, `d06` |
| Real-time status: paused → Resume → live → succeeded | pass: `d07`–`d09` |
| Cancel with the confirm dialog and audit reason | pass: `d10`, `d11` |
| Retry of the cancelled run | **partial: see finding F-1.** Resuming it then succeeds: `m05-retried-still-paused`, `m06-resumed-succeeded` |
| Failed run and failed step | pass: `d14`, `d15`, `m06-failed` |
| Refusal: pausing a finished run gives 409 `task_finished` | pass |
| Empty state (status filter "Awaiting approval") | pass: `d16` |
| Loading state (list delayed 4 s) | pass: `d17` |
| Error state (backend actually stopped) | pass, app-level "Can't reach Aureon" screen: `d18` |
| Approval controls | **not exercisable:** the inbox renders (`d19`, empty). No approval request can be produced: built-in drafts cannot be validated without an artifact, and graph-step approvals are Phase 4. |

## 6. Security restrictions in force

- **Untrusted plugins refused:** `SANDBOX_MIN_ISOLATION_UNTRUSTED` can only be `runsc`, and
  gVisor is not installed.
- **Sandbox off:** `SANDBOX_ENABLED=false`, and the `sandbox` profile is not in
  `COMPOSE_PROFILES`. No service mounts the Docker socket read-write.
- **SR-08 fixed:** the python-only scope follows raw threads and thread pools.
- **SR-06c fixed:** a tamper-evident violation channel; tampering is itself a policy violation.
- **SR-09 narrowed:**
  - Docker Engine API allowlist, owned containers only;
  - pinned names, label-filtered listing, configured image only;
  - create body re-checked at the transport.
- **Plugin catalogue:** no plugin was activated. There are 9 drafts.
- **gVisor:** prepared as `PHASE_3_GVISOR_RUNBOOK.md`, not executed.

## 7. Findings and remaining blockers

- **F-1 (minor, open):** a run cancelled **while paused** keeps `paused = true`. A retry then
  re-queues its steps, but nothing runs until **Resume** is pressed. Nothing is lost, and the
  UI shows "Queued · paused" with Resume enabled.

  Fix options (Phase 3 follow-up):
  - have `retry_run` clear the pause, or
  - have the retry dialog say "the run stays paused".
- **F-2 (rollback caveat, open):** downgrading 0045 and upgrading again drops
  `orch.workflow_versions.schema_version` and `plan`. Existing v2 workflow versions then read as
  v1 and cannot start (`plan_missing`). The rows are immutable (trigger), so the app cannot
  repair them. The repair was tested on the rehearsal copy (`PHASE_3_DEPLOYMENT_RUNBOOK.md` §5):
  1. recompile the plans with `workflows.compile_v2`;
  2. as a superuser, inside one transaction, disable `workflow_versions_immutable`;
  3. set `schema_version = 2`, `plan` and `plan_sha256`;
  4. re-enable the trigger.

  Production now has v2 versions (the three demos), so this applies to any future downgrade.
- **F-3 (UX, minor):** wide parallel levels of the DAG need horizontal scrolling on phones. The
  container scrolls; nothing is clipped.
- **Blocker B-1:** signed-in browser testing against **production** needs either the owner to
  sign in, or approval to create a temporary test account.
- **Blocker B-2:** untrusted plugin execution needs the gVisor installation (sudo, a separate
  approval) and then the launcher enablement review.
- **Open from earlier:**
  - TD-07 (server CI gate, needs sudo);
  - retention windows (cleanup stays disabled);
  - the `db-test` job is not yet a *required* status check on `main`; only `test` is required.
