# Phase 3: deployment report (2026-12-23)

**Status: Phase 3 completed** (owner sign-off 2026-12-23). Open items carry forward in `PHASE_4_HANDOVER.md` §3.

Phase 3 is deployed: backend first, then the Astra frontend. The closure fixes F-1 and F-2
followed on the same day (§9: `main` **ee1be99**, `dev02` **13feb2d**). Untrusted plugins and the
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

  Fixed in PR #92 / Astra #139 (see §8); not yet deployed.
- **F-2 (rollback caveat; fixed in PR #92, see §8):** downgrading 0045 and upgrading again drops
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
- **Blocker B-1 (closed in §8):** signed-in browser testing against **production** needs either the owner to
  sign in, or approval to create a temporary test account.
- **Blocker B-2:** untrusted plugin execution needs the gVisor installation (sudo, a separate
  approval) and then the launcher enablement review.
- **Open from earlier:**
  - TD-07 (server CI gate, needs sudo);
  - retention windows (cleanup stays disabled);
  - the `db-test` job is not yet a *required* status check on `main`; only `test` is required
    (now required, see §8).

## 8. Closure (2026-12-23, after the deployment)

### Commits

| Item | Where | State |
|---|---|---|
| F-1 + F-2 backend fix | PR #92, `fix/phase3-closure` @ `0025981` | CI `test` pass (10m53s), `db-test` pass (30m22s); **not merged** (merging deploys; awaiting owner approval) |
| F-1 Astra retry dialog | ASTRA-FRONTEND PR #139, `fix/phase3-retry-pause` @ `a00d3ce` | `build` pass; **not merged** (needs PR #92 deployed first) |
| Places renumbering | PR #89 `claude/places` @ `edcbaae` (merge of `main` + 0045 → 0050) | pushed; PR comment explains the remaining closure-lock work |
| Required checks on `main` | branch protection | now `test` **and** `db-test` (strict) |
| gVisor owner commands | `scripts/ops/gvisor-owner.sh`, runbook §0 | prepared; not run |

Production is still `main` **e3d7edf** / `dev02` **7af2ca4**, migration head **0049**.

### F-1: explicit pause state on retry

- **API:** `POST …/runs/{id}/retry` takes `paused` (default `false`). The retried run always gets the requested state. Nothing is inherited.
- **Trace:** `run_retry_requested` records `paused` and `was_paused`.
- **Idempotency:** `paused` is part of the request digest.
- **Astra:** the retry dialog has a "Keep the run paused" option, off by default. If the run was paused when it stopped, the dialog says that retrying does not keep that pause.
- **Tests:** three engine tests, one API test, two Astra tests.
- **Live:** the authenticated test below confirmed today's production still has F-1 (`queued · paused` after a retry until Resume). The fix is not deployed.

### F-2: rollback keeps Phase 3 data

The new behaviour of the 0045/0047/0049 downgrades is described in `PHASE_3_DEPLOYMENT_RUNBOOK.md` §5.3: a private `aureon_rollback_kept` schema, restore of unchanged rows on re-upgrade, and refusals while graph runs are unfinished or leftovers remain.

`tests/test_migrations_rollback_keep_db.py` covers:
- a populated database with immutable v1 and v2 versions;
- Phase 2 activity while downgraded;
- exact restores, with the trigger active again;
- identity continuity;
- CASCADE / SET NULL semantics;
- an empty database.

The existing 0010→head drill passes.

### Authenticated browser test on the live site (B-1 closed)

- **Accounts:** two temporary accounts, `p3-closure-a@example.invalid` and `p3-closure-b@example.invalid`. Role `user` (scopes `agents:read`), no admin.
  - Created with the app's own functions; audit event `test_account_created`.
  - Passwords were random, read from a 0600 file through stdin, never printed, and shredded afterwards.
  - **Afterwards:** `is_active=false`, every session revoked (1 each), audit event `test_account_disabled`. Rows and audit history are kept (create, login, start, pause, cancel, retry, resume, disable).
- **Site:** `https://svskhd8.taila439d5.ts.net`.
  - Desktop, 1440×900: account A.
  - iPhone 13: account B.
- **Result:** 11/11 checks passed, 0 page errors. Screenshots (13): `/mnt/spasta-data/backups/predeploy-phase3-20261223T094718Z/phase3-closure-evidence/screenshots/`.

| Check | Result |
|---|---|
| Sign-in as a `user`; runtime empty state | no runs of its own; empty state rendered |
| Permissions refused | admin's run: GET 404, pause 404; create workflow version 403; plugin lifecycle `validate` 403; step reconcile 403 (admin only) |
| Cross-user isolation (B on mobile) | B lists 0 runs; A's run: GET 404, retry 404 |
| Graph run paused → DAG → cancel (confirm dialog) | passed; cancelled run keeps `paused=true` |
| Retry of that run (production, before the F-1 fix) | `queued · paused` until Resume (F-1 confirmed live), then succeeded |
| Trace | 74 events incl. `run_paused`, `cancel_requested`, `run_retry_requested`, `run_resumed` |
| B's own run on mobile | live → succeeded |
| Zero AI | all three runs `ai_calls 0`, `ai_tokens 0`; `ai.usage` 317 rows / 5 923 459 tokens before and after |

Not covered:
- **Logout:** the script's logout call used a wrong path (404). The sessions were revoked when the accounts were disabled.
- **Approval controls:** still not exercisable. There are no approvable built-in drafts, and untrusted plugins stay off.

### F-3: deferred to Phase 6

- No functional accessibility issue was found. The DAG container scrolls and nothing is clipped. Step nodes are buttons with accessible names ("<key>: <status>"), and the tests selected them that way.
- Not checked: a dedicated keyboard-only and screen-reader pass.

### Production services (12:40 UTC)

- **Containers:** the same 24 containers and images as before the test. 18 report `healthy`; the rest have no health check, as before. API health 200.
- **Data:** migration head 0049; the prod deploy stash is intact.
- **Logs:** no errors in market-live, music, orchestrator, research or Redis.
- **Scheduler:** `dhan-auto-login` is failing as it did before the deploy; other jobs succeeded.
- **Warnings that predate this work:**
  - `aureon-coding`: `app_settings_report_failed` (ConnectionError every 5 min). `coding-worker` is only on the `private-ai` network and cannot reach `aureon-redis`. Its compose service and the reporting code are identical before and after Phase 3. Logs from before the 11:04 deploy are gone (the container was recreated), so I could not compare against the old logs.
  - `aureon-api`: `ai_models_unavailable` (`anthropic`, `ai_auth_failed`), 8 warnings since 11:38. The provider rejects the configured credential when the model list is requested. Phase 3 made no AI calls and did not change provider configuration. The credential needs the owner.

### Remaining limitations

1. ~~PR #92 (F-1/F-2) and Astra #139 are not deployed.~~ Deployed with owner approval; see §9.
2. PR #89 (Places) cannot merge yet. Its edits to shared modules change the integrity closures of all 45 released built-ins. The owner of that PR must move those edits out of the closure modules and add only the 8 Places lock entries.
3. gVisor is not installed (owner runs `scripts/ops/gvisor-owner.sh`). Untrusted plugin execution and the sandbox launcher stay **disabled**.
4. TD-07 (server CI gate, sudo) and retention windows are still open.
5. The approval controls have no live test target.
6. The coding-worker Redis reachability and the Anthropic credential warning are outside Phase 3 and are reported for the owner.

## 9. Final deployment (2026-12-23, owner-approved)

The owner approved deploying PR #92 and Astra PR #139. Places PR #89, gVisor, the sandbox
launcher and untrusted plugins were left alone. Phase 4 has not started.

### Commits

| | Before | Deployed |
|---|---|---|
| Backend `main` | `3a3ceb7` | **`ee1be99`**: merge of PR #92 (`fix/phase3-closure` @ `74cb560` = `0025981` + `main` `3a3ceb7`) |
| Frontend `dev02` | `7af2ca4` | **`13feb2d`**: merge of PR #139 (`fix/phase3-retry-pause` @ `a00d3ce`), release `13feb2d1d9cd` |
| Migration head | `0049` | **`0049`**: no new revision. F-2 changes only the downgrade/upgrade bodies of 0045, 0047 and 0049. |

Deploy log:
- `14:59:30Z backend deploy 3a3ceb73a4c3 -> ee1be9955f9c`, then `15:04:07Z backend OK ee1be9955f9c healthy and verified`.
- `15:05:24Z frontend deploy 7af2ca48a1e1 -> 13feb2d1d9cd`, then `15:07:03Z frontend OK 13feb2d1d9cd live`.

### CI (PR #92 @ `74cb560`, after updating with `main`)

| Check | Result |
|---|---|
| `test` (required) | pass, 7m55s |
| `db-test` (required; PostgreSQL 17, `pytest -m db`, includes `test_migrations_rollback_keep_db.py`) | pass, 32m9s |
| Astra `build` (PR #139 @ `a00d3ce`, contains `dev02` `7af2ca4`) | pass, 1m47s |

### Backups and rollback readiness (before merging)

Backups are in `/mnt/spasta-data/backups/predeploy-phase3-final-20261223T142348Z/`:
- `spasta-full.dump`, `globals.sql`, `spasta_migration.dump`;
- `www-spasta.tgz` (release `7af2ca48a1e1` plus `current`);
- `config/` (env, compose override, deploy poller, nginx, `containers.txt`, `images.txt`, `deployed-shas.txt`).

Checks and tags:
- **Checksums:** `SHA256SUMS`.
- **Dumps:** both list cleanly with `pg_restore -l`.
- **Restore:** a full restore into a throwaway PostgreSQL 17 matched production exactly on the Phase 3 data digest. Counts were:
  - 7 workflow versions, 14 tasks, 152 steps, 54 plugin versions, 149 executions;
  - 6 side effects, 4 control requests, 724 events;
  - 1 384 audit rows; `ai.usage` 317 / 5 923 459.
- **Image tags:** images were tagged `aureon-{agentic,coding,music,imaging,sandbox}:rollback-p3final` (from `:dev`) and `aureon-{imaging,coding,music}:running-p3final` (the running worker images). This is on top of the `:rollback` tags `deploy.sh` rotates and the older `:rollback-phase3`. The list is in `config/rollback-tags.txt`. Nothing was deleted.

### F-2 on a populated production copy

This ran on the restored copy with the PR code (`74cb560`), as `aureon_migrator`.

1. **Downgrade `0049 → 0044`** kept rows in the private `aureon_rollback_kept` schema:
   - 3 workflow versions, 6 tasks, 86 steps;
   - 46 plugin versions, 116 executions, 6 side effects;
   - 4 control requests.

   `aureon_app` and `aureon_readonly` have no `USAGE` on that schema.
2. **Upgrade back to `0049`** restored everything:
   - The Phase 3 digest is **identical** to production's.
   - The kept schema is gone.
   - `workflow_versions_immutable`, `plugin_versions_immutable` and `artifacts_immutable` are enabled again.

**Restore finding:** database-level grants are not part of `pg_dump`. On the first attempt the downgrade refused, transactionally, with `permission denied for database spasta`. After applying production's database ACL it passed. That ACL is `aureon_migrator=CTc`, `aureon_app=Tc`, `aureon_readonly=c` (the grants in `deploy/sql/roles.sql`) plus the default `PUBLIC=Tc`.

So, after a restore from dump, re-run `deploy/sql/roles.sql` (or those `GRANT … ON DATABASE` lines) before any downgrade. Production already has the grants.

### Backend and frontend validation

- **Containers:** all `aureon-*` containers were recreated and are healthy. `/api/health` returns 200 locally and on the public site. No `sandbox-launcher` container exists.
- **Settings:** `SANDBOX_ENABLED=False`, `SANDBOX_LAUNCHER_URL` is empty, and `SANDBOX_MIN_ISOLATION_UNTRUSTED=runsc`.
- **Plugin closure lock:** `python -m app.plugins.closure --check` exits 0.
- **API schema:** `RuntimeRetryIn` fields are `paused` and `step_keys`.
- **Astra:** the lazy chunk `RuntimeConfirmDialog-hGSLw8GD.js` is served (200) and contains "Keep the run paused" and the was-paused note.
- **Prod deploy stash:** intact.

### Authenticated test on the live site (F-1 deployed)

- **Accounts:** two new temporary accounts, `p3-final-a@example.invalid` (A, desktop 1440×900) and `p3-final-b@example.invalid` (B, iPhone 13).
  - Role `user`, scopes `agents:read`.
  - Same handling as §8: random passwords in a 0600 file via stdin, never printed, then shredded.
- **Result:** **15/15 checks passed**, 0 page errors. Evidence (18 screenshots, logs, query output) is in `…/predeploy-phase3-final-20261223T142348Z/evidence/`.

| Check | Result |
|---|---|
| Sign-in as a `user`; runtime empty state | passed |
| Permissions | admin's run: GET 404, pause 404; create version 403; plugin `validate` 403; reconcile 403 |
| Cross-user (B on mobile) | B lists 0 runs; A's run: GET 404, retry 404 |
| Graph run paused → DAG → cancel while paused | passed (`paused=true` kept on the cancelled run) |
| **Retry, default ("run immediately")** | dialog shows the pause choice and the was-paused note. Afterwards the run is **not paused** and succeeds without Resume. Trace `run_retry_requested` shows `paused:false, was_paused:true`, 13 steps. |
| **Retry with "Keep the run paused"** | the note says nothing runs until Resume. The run is held `queued · paused` with 15 steps pending, then Resume → succeeded. |
| Recovery: worker restart | a products run was held paused (15 pending), and `orchestrator-worker` was restarted. The pause survived (`queued`, `paused=true`, 15 pending). Resume → succeeded. |
| Exactly-once | in all 4 test runs, executions = steps (13, 13, 15, 15), one per step, all `succeeded`, isolation `inproc` (trusted built-ins) |
| Traces | 73 events on the retried run. Every execution has a `correlation_id`. |
| Artifacts | 4 artifact refs (one per `artifact` step). All resolve to stored artifacts with a version, owned by the run's owner. Checked in the database; a cross-user artifact fetch over the API was not run. |
| Zero AI | all runs `ai_calls 0`, `ai_tokens 0`. No `ai.usage` row references a test run. `ai.usage` 317 / 5 923 459 before and after. Month spend $0.011016 unchanged; the last usage row is from 03:07Z. |
| Sign-out | `POST /api/auth/logout` → 204 for every session (the §8 path error is fixed) |

**Afterwards:**
- Both accounts are `is_active=false`, with 0 live sessions (A had 2 sessions, B had 1, all revoked by sign-out). Audit event `test_account_disabled` was recorded.
- Audit history is kept: create 2, login 3, logout 3, run started 4, pause 3, cancel 2, retry 2, resume 2, disable 2.
- No audit detail since the test contains a password.

### Existing services (15:13 UTC)

- **Containers:** 22 production containers are up (the rehearsal container has been removed). Every container with a health check is `healthy`. KRATOS, OpenSEO and private-ai were not restarted.
- **Logs since the deploy:** no errors in orchestrator, dhan-feed, market-live, research, music or imaging.
- **Scheduler:** all jobs succeeded except `dhan-auto-login`, which still fails with `dhan_refused`, as before.
- **Warnings that predate this work** (both unchanged; see §8):
  - API `ai_models_unavailable` / `ai_auth_failed`;
  - coding worker `app_settings_report_failed` / `ConnectionError`.

### Still open (carried into `PHASE_4_HANDOVER.md` §3)

1. PR #89 (Places) is **not merged**. The plugin closure-lock conflicts must be resolved first.
2. gVisor is not installed. The owner runs `scripts/ops/gvisor-owner.sh`. Untrusted plugins and the sandbox launcher stay **disabled**.
3. F-3 is deferred to Phase 6. TD-07 and retention windows are open. The approval controls still have no live test target.
4. Owner items outside Phase 3: the Anthropic credential, and coding-worker reachability to Redis.
