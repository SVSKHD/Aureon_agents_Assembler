# Phase 4: Production deployment report (dark launch)

**Status: Phase 4 is COMPLETED and deployed in dark-launch mode** (closure §13). All mandatory gates and deployment checks
passed (one probe was corrected and re-run; §6.3). The Dynamic Agent Builder, builder AI,
generated Python execution, generated-plugin activation and untrusted sandbox execution are all
off. Phase 5 has not started.

Date: 2026-12-25 (UTC). Approval: the owner's "PHASE 4 — PRODUCTION DEPLOYMENT APPROVAL" for
backend PR #94 and frontend PR #141.

## 1. Deployed commits

| | Before | After | Merged | Live |
|---|---|---|---|---|
| Backend `main` | `566d2da` (Learning Studio, PR #95) | **`7dd8725`** (merge of #94, head `6ca696c`) | 08:44:26Z | `backend OK 7dd87253542c healthy and verified` 08:51:14Z |
| Frontend `dev02` | `20124fc` (Learning Studio, PR #142) | **`4d231f7`** (merge of #141, head `61cd9c6`) | 08:52:44Z | `frontend OK 4d231f7dbd9d live` 08:55:39Z |
| Migration head | `0051` (Learning) | **`0052`** (builder) | | `Running upgrade 0051 -> 0052`, check `at_head` |

### 1.1 Integration change made before merging (mandatory)

While Phase 4 waited for approval, Learning Studio was merged and deployed with **its own
revision `0051`**. The builder migration was also `0051`, so merging as-is would have given
Alembic two `0051` revisions and failed the deploy's `migrate` step. Fixed on the branch:

* `0ba9421`: `main` merged into the branch. The builder migration was renamed
  `20261225_0052_builder.py` (revision `0052`, down_revision `0051`).
  * Its budget CHECK keeps `learning` in both directions.
  * The policy marker is now `phase4:0052`.
  * Two conflicts were resolved: `roles.sql` lists `learning` and `builder`; `budget.py` resolves both caps.
  * Tests and docs renumbered.
* `6ca696c`: nightly backup coverage (§3.2).
* Frontend `61cd9c6`: `dev02` (Learning tab) merged into the branch, with no conflicts.

## 2. CI evidence (latest commits)

| PR | Head | Check | Result |
|---|---|---|---|
| #94 | `6ca696c` | `test` | pass, 8m35s |
| #94 | `6ca696c` | `db-test` | pass, 38m27s |
| #141 | `61cd9c6` | `build` | pass (`Supabase Preview` skipped, as on every PR) |

* Branch protection on `main` requires `test` and `db-test`, strict. Merge state was `CLEAN`,
  and both merges used `--match-head-commit`.
* **Local, after the renumbering:**
  * ruff and format are clean, with a single Alembic head (`0052`).
  * 79 passed: migration, roles, DB integration, rollback keep, Learning (3 files), builder audit
    roles, Phase 3 lifecycle API and agents.
  * `test_ops_scripts.py`: 32 passed, 2 skipped (shellcheck is not installed).
  * Frontend in node:22: **576/576**, `vue-tsc -b` OK, vite build OK.

## 3. Pre-deployment

| Check | Result |
|---|---|
| Production commits | backend `566d2da`, frontend `20124fc` (`releases/20124fcf5e01`) |
| Migration head | `0051` |
| Plugin closure | `python -m app.plugins.closure --check` exit 0 in production and on the release head |
| Plugin registry | 53 active, 9 draft; integrity hash over (id, version, checksum, closure checksum, artifact sha, lifecycle) `ce59ca2f597fe22da8813d53cdde52c1` |
| Unfinished graph runs | none (18 tasks, all `succeeded`) |
| Production stash | `stash@{0}: On main: deploy.sh 2026-12-12T03:44:29Z: local edits before bfc8b72576b6`: intact before and after |
| Health | local and public `/api/health` 200; `/api/health/ready` ready |

### 3.1 Backup

`/mnt/spasta-data/backups/predeploy-phase4-20261225T075934Z/` (mode 700):

* `spasta-full.dump`: `pg_dump -Fc` of the whole database, all schemas. 60,380,338 bytes; sha256 `5fc8549f…3523`.
* `globals.sql`: roles and memberships (`pg_dumpall --globals-only`).
* `database-acl.txt`: the database-level ACL, which `pg_dump` does not carry.
* Alembic head, backend commit, frontend release, image ids, `pg_dump` version.
* `SHA256SUMS`, verified with `sha256sum --strict -c`.
* `evidence/` (every log and result in this report, with its own `SHA256SUMS`).
* Rollback image tags `:rollback-phase4` (ids match the running containers before the deploy):
  * `aureon-agentic` `ededc0b47e19`
  * `aureon-coding` `a1a98adab9f6`
  * `aureon-music` `89aee62f3c3e`
  * `aureon-imaging` `49886a63dadf`
  * `aureon-sandbox` `3f45e395689d`

  Earlier tags (`:rollback`, `:rollback-phase3`, `:rollback-p3final`) were kept.

### 3.2 Scheduled backup coverage (corrected)

**Before the fix:**
* `aureon-backup.timer` (daily 20:49Z) runs `/opt/private-ai/aureon/scripts/ops/backup.sh`, i.e.
  the production checkout.
* Its `OWNED_SCHEMAS` covered 9 of the 18 app schemas.
* It left out `aureon devops orch music plugins fitness places learning` (workflows, the plugin
  registry and five feature schemas), and `builder` after 0052.

**The fix (`6ca696c`, deployed with #94):**
* Adds them to `scripts/ops/lib.sh`.
* Updates `test_ops_scripts.py`.
* A `--dry-run` lists all 18 `-n` schemas.
* `pg_dump -n` skips a schema that does not exist yet.

**Still not covered:**
* Database-level ACLs (B-12).
* Data dirs other than `images` and `finance-attachments` (for example `music`): not changed;
  the owner can decide.

### 3.3 Isolated PostgreSQL 17 restoration

* **Setup:**
  * Container `postgres:17` (17.11), `--network none`.
  * Restore order: `globals.sql` first. Its only error was the expected `role "spasta" already exists`.
  * Then `pg_restore --exit-on-error` of the full dump: exit 0, 34 s.
* **Rows:**
  * 164 tables on both sides.
  * 158 have identical exact row counts.
  * 6 append-only tables differ, all with production ahead: production kept writing after the dump.
    * `agents.agent_logs`, `agents.agent_runs`
    * `devops.events`, `devops.repo_events`
    * `github.workflow_runs`, `trading.reconciliations`
* **Identical between restore and production:**
  * 193 foreign keys, 0 not valid.
  * Non-internal triggers and the 4 `aureon*` roles.
  * Grants: 490 rows, same md5.
  * Alembic head `0051`.
  * Plugin integrity hash.
* The restore container (and its volume) was removed after the rehearsal; the evidence is kept.

## 4. Migration rehearsal (on the restored production data)

Release-head code (`6ca696c`) was mounted into the production image `aureon-agentic:dev`. It ran
`python -m app.workers.migrate` as `aureon_migrator` (the deploy's own path) against clones of the
restore.

| Gate | Result |
|---|---|
| Upgrade 0051 → 0052 | exit 0, ~3 s; `--check` → `at_head` |
| First attempt | refused transactionally: `permission denied for database`. The clone lacked production's database ACL (not in `pg_dump`). Fixed by mirroring the ACL; production has `aureon_migrator=CTc`. Same finding as Phase 3. |
| Builder privileges (app role) | SELECT+INSERT on the append-only tables; no DELETE; `UPDATE` only on `ai_calls(workflow_proposal_id)` and proposal tables as designed; no CREATE on `builder`; PUBLIC none; readonly SELECT only; schema owner `aureon_migrator` |
| Non-builder grants | **unchanged** by 0052 (diff empty) |
| `roles.sql` re-apply | succeeds ("nothing dropped") and leaves builder privileges identical. **But it widens 4 existing grants** (below). |
| Phase 3 approval behaviour | `audit.approval_policies`: every existing row byte-identical; one row added, `builder.workflow` (1 approver, no self-approval, re-auth 300 s, high). `plugin.version` still resolves to the `*` fallback (CI `test_lifecycle_api_db` passes). |
| Immutable plugin integrity | integrity hash unchanged; `UPDATE plugins.plugin_versions SET checksum=…` refused: `plugin version analysis.compare.numeric@1.0.0 is immutable` (as app role and as superuser) |
| Populated rollback | 6 builder rows seeded as `aureon_app`. `alembic downgrade 0051` exit 0: it kept all six tables in `aureon_rollback_kept` with an identical content digest (`4b79e43d…`), recorded the 7 external FKs, removed only `builder.workflow`, and restored the budget CHECK *with* `learning` |
| Kept data | 0 FKs from kept tables to other schemas (pins nothing); schema ACL `aureon_migrator` only, so `aureon_app` gets `permission denied for schema` |
| Re-upgrade | exit 0: digest identical, **7/7 external FKs restored, 0 NOT VALID**, 3 triggers back, policy back, keep tables gone, privileges identical |

### 4.1 Decision: `roles.sql` was not re-applied in production

On the production data, `roles.sql` (the copy on `main` *and* the Phase 4 one) gives `aureon_app`
four privileges that the migrations had narrowed:

| Table | Production now | After `roles.sql` |
|---|---|---|
| `orch.control_requests` | INSERT, SELECT | + DELETE, UPDATE |
| `orch.side_effects` | INSERT, SELECT, UPDATE | + DELETE |
| `plugins.artifacts` | INSERT, SELECT | + UPDATE |
| `plugins.lifecycle_requests` | INSERT, SELECT | + UPDATE |

* This is pre-existing: it reproduces with `main`'s `roles.sql` on the unmigrated restore.
* Migration 0052 grants `builder` correctly by itself, so the re-apply is **not required**.
  Running it would weaken Phase 2/3 controls, so it was **not run**.
* The runbook's "re-apply roles.sql" step is superseded until `roles.sql` is fixed (handover B-11).

## 5. Deployment

* The poller picked up `7dd8725` at 08:44:45Z.
* Build: 4 images in 5m11s.
* `migrate`: 0051 → 0052, then `migrations: at head`.
* `up -d`, and readiness passed: `backend OK 7dd87253542c healthy and verified` (08:51:14Z).
* All 9 `aureon-*` app containers were recreated and are healthy. `aureon-redis` and
  `aureon-docker-proxy` were unchanged.
* After backend verification (§6.1), the frontend PR was merged:
  * build 14 s;
  * `current -> releases/4d231f7dbd9d` (08:55:39Z);
  * the previous release `20124fcf5e01` is kept.

## 6. Production verification

### 6.1 Backend and database

| Check | Result |
|---|---|
| Health | local `/api/health` 200, `/api/health/ready` ready (postgres, redis, data root); public `https://svskhd8.taila439d5.ts.net/api/health` 200 |
| Migration state | `0052`; snapshot diff vs before: only head, schema `builder`, policy `builder.workflow` |
| Effective flags (read from the running API's settings) | `BUILDER_ENABLED=False`, `BUILDER_AI_ENABLED=False`, `BUILDER_AI_BUDGET_USD=0`, `SANDBOX_ENABLED=False`, `SANDBOX_LAUNCHER_URL` empty, `SANDBOX_MIN_ISOLATION_UNTRUSTED=runsc`. Docker runtimes: `runc` only (no `runsc`); no sandbox or launcher container. |
| `/api/v1/builder/status` (live) | `enabled:false`, `ai_enabled:false`, `ai_block:builder_ai_disabled`, `budget_usd:"0"`, `budget_spent_usd:null`, `sandbox.available:false` (`sandbox_disabled: SANDBOX_ENABLED is false`, required `runsc`), `generated_execution:"blocked"` |
| Privileges | production builder privileges identical to the rehearsal; non-builder grants identical to before (the narrow grants kept) |
| Plugin registry | 57 plugins, 53 active, 9 draft; integrity hash `ce59ca2f…` unchanged; `closure --check` exit 0 |
| Workers | API, orchestrator, research, music, imaging, market-live: 0 errors since start. Scheduler: every job succeeded except `dhan-auto-login` (`dhan_refused`) and `dhan-reconcile` (Dhan not configured), which have failed continuously since 2026-12-22 (1,716 and 504 failures before this deploy). Coding worker: one `app_settings_report_failed` ConnectionError (known coding-worker Redis item). dhan-feed waits for a Dhan login (pre-existing). |

### 6.2 Live authenticated test (public site)

**Accounts** (same pattern as Phase 3):
* Two temporary role-`user` accounts, `p4-dark-a@example.invalid` (A) and
  `p4-dark-b@example.invalid` (B).
* Created with the app's own functions.
* Passwords were random, sent on stdin from a 0600 file, never printed, and shredded afterwards.

**Afterwards:**
* `is_active=false`, 0 live sessions.
* Audit kept: `test_account_created` 2, `login` 3, `logout` 3, `workflow_run_started` 2,
  `test_account_disabled` 2.

**Devices and evidence:**
* A on desktop (1440×900), B on iPhone 13.
* 0 page errors.
* Screenshots are in `evidence/shots/` (8).

| Check | Result |
|---|---|
| Anonymous | builder status, builder requirements (GET, POST), runtime runs, plugins: all 401 |
| Sign-in and shell (A) | signed in as `user`; day strip and the 7 section tabs render (Learning included) |
| Builder dark state (A) | `status` as above |
| Every builder route (15) | `503 builder_disabled` for capabilities, requirements (list, create with `ai_mode` off and allowed, get), proposals (create compose/ai, get, revise, submit), gap spec, plugin proposals (generate, get, register), usage. See 6.3. |
| Bypass variants | `//requirements` 404, `/Builder/` 404, `%72equirements` 503, `status/../requirements` 503, `X-HTTP-Method-Override` 503, spoofed `X-Builder-Enabled`/`X-Forwarded-For` 503, PUT 405, DELETE 405; trailing slash is a redirect (not followed; not 2xx). **No 2xx.** |
| Agent Builder UI | desktop (More menu) and mobile (`?view=builder`) show "The Agent Builder is switched off on this Aureon server" with honest status: AI off, budget $0.00 · spent unknown, sandbox not available, generated code never executed |
| Authorization | A on the admin's run: GET 404, pause 404; create workflow version 403; plugin `validate` 403; step reconcile 403 |
| Fixture workflows | A `demo.trading_research` succeeded (13 steps, `ai_calls 0`, `ai_tokens 0`); B `demo.products_parallel` on mobile succeeded (15 steps, `ai_calls 0`, `ai_tokens 0`) |
| Cross-user runs | B lists 0 runs; A's run: GET 404, retry 404, events 404; A on B's run: 404 |
| Cross-user artifacts | A's run artifact `a3c5e2d3…`: A 200; B 404 on the artifact and on `versions/1` |
| Sign-out | `POST /api/auth/logout` 204 for both |

### 6.3 Corrected probe (not hidden)

* On the first run, 3 of the 15 builder-route probes returned **422**, not 503: my inputs were
  invalid.
  * `capabilities` needs `?q=`.
  * `ai_mode` is `off|allowed`, not `ai`.
  * A gap key must match `^[a-z][a-z0-9_]{0,39}$`, which `gap.x` does not.
* A 422 is FastAPI's request validation answering before any builder handler runs, so it is not a
  bypass. Still, that step was marked FAIL.
* After the inputs were corrected, a re-run of that probe as A gave **15/15 `503 builder_disabled`**
  (`evidence/probe-builder.log`).
* So the first run's result is 15/16 steps passed; with the corrected re-run, all checks pass.

### 6.4 Not verified (blocked by feature flags; not reported as passed)

* Every builder function with the builder **on**:
  * reuse, compose, approval;
  * gap reports, plugin drafts;
  * builder cross-user 404s, the second-approver flow.
* Demo A/B/D of the runbook's §4 need stage 5 (`BUILDER_ENABLED=true`, separate approval).
* Real AI, sandbox execution, generated-plugin activation: off by design.
* Not investigated: after one Escape on the menu-opened Agent Builder (live desktop), one
  `[role=dialog]` was still present 500 ms later. The screenshot taken before Escape is correct.
  Recorded with the Escape-key item (B-14).

## 7. Feature flag states (production, read from the running API)

| Flag | State |
|---|---|
| `BUILDER_ENABLED` | **false**: Dynamic Agent Builder off (503 on every route but `/status`) |
| `BUILDER_AI_ENABLED` | **false**: builder AI off (`ai_block: builder_ai_disabled`) |
| `BUILDER_AI_BUDGET_USD` | **0** |
| `SANDBOX_ENABLED` | **false**: untrusted sandbox execution off; no launcher; untrusted isolation requires `runsc`, which is not installed |
| Generated Python execution | **blocked** (`generated_execution: "blocked"`) |
| Generated plugin activation | none: registry unchanged (53 active, 9 draft); a draft cannot be activated without sandbox validation |

No flag was changed in production; these are the shipped defaults.

## 8. AI usage before and after

| | Rows | Tokens | Cost (USD) | Last row |
|---|---|---|---|---|
| Before deploy (07:57Z) | 325 | 5,923,459 | 37.143505 | id 325, 03:07:16Z |
| After deploy (08:51Z) | 325 | 5,923,459 | 37.143505 | id 325 |
| After the live test (08:58Z) | 325 | 5,923,459 | 37.143505 | id 325 |

The two fixture runs recorded `ai_calls 0`; 0 `ai.usage` rows reference them. Builder tables:
0 rows (`builder.ai_calls` empty).

## 9. Resource consumption

| | Before (08:13Z) | After (08:58Z) |
|---|---|---|
| Load average (1m) | 0.52 | 2.26 (the deploy build and the browser test had just finished) |
| RAM available | 9,333 MiB | 9,492 MiB |
| Root disk free | 5.3 GB (98%) | 7.2 GB (97%) |

Container memory:

| Container | Before | After |
|---|---|---|
| api | 293 MiB | 321 MiB |
| orchestrator | 148 MiB | 152 MiB |
| scheduler | 218 MiB | 190 MiB |
| research | 184 MiB | 181 MiB |

Others were within ±10 MiB.

**The root disk is the main operational risk.** Removing this session's rehearsal container freed
4 GB before the build. Nothing of production was pruned.

## 10. Rollback instructions

1. **Code.** Two ways:
   * Re-tag `aureon-{agentic,coding,music,imaging}:rollback-phase4` to `:dev`, then run
     `docker compose up -d` in `/srv/projects/Aureon_agents_Assembler`.
   * Or revert merge `7dd8725` on `main` (the poller redeploys).
2. **Frontend.** Point `/srv/www/spasta/current` to `releases/20124fcf5e01`, or revert `4d231f7`
   on `dev02`.
3. **Database** (only if the schema must go): with the **0052 image**, run
   `python -m alembic downgrade 0051` as the migrator **before** starting the old image.
   * It keeps any builder rows in `aureon_rollback_kept` and removes only `builder.workflow`.
   * Learning `0051` stays.
   * `deploy.sh`'s automatic rollback only re-tags images; it does not downgrade the database (B-13).
4. **Restore from backup** (last resort): `predeploy-phase4-20261225T075934Z`.
   * Apply `globals.sql`, then `pg_restore` the full dump into a new database.
   * Apply `database-acl.txt` (or the ACL part of `roles.sql`).
   * Verify against `evidence/rows-*.txt`.
5. Do not delete images, volumes, releases, backups or the production stash.

## 11. Remaining blockers (carried forward)

| Item | State |
|---|---|
| gVisor installation and isolation validation (B-1, B-2) | open; owner |
| Anthropic credential replacement (B-3) | open; real AI stays no-go |
| Daily AI budget concurrency race (B-3b) | open; bounded by AI off and a $0 budget |
| Independent builder approver account (B-8) | open; needed before enabling the builder |
| Generated-plugin approval policy (B-8) | open; `plugin.version` still uses the `*` fallback (self-approval allowed) |
| Coding-worker Redis connectivity (B-4) | open (seen again after deploy) |
| TD-07 deployment CI gate (B-5) | open; needs sudo |
| Phase 3 UTF-7 validation gap (B-3c) | open |
| Deep-link Escape-key issue (frontend; B-14) | open |
| Screen-reader accessibility validation (B-10) | open |
| Retention policy configuration (B-6) | open |
| `roles.sql` widens four grants (B-11) | **new**; do not run `apply-db-roles.sh` until fixed |
| DB ACLs not in `pg_dump` (B-12) | **new** |
| Auto-rollback does not downgrade the DB (B-13) | **new** |
| Root disk at 97% | **new** operational risk |
| Scheduled backups missing schemas (B-7) | **fixed and deployed**; first run 20:49Z |
| Cross-user artifact retrieval in production (B-9) | **verified** for runtime artifacts |

## 12. Go/no-go after deployment

| Decision | Recommendation |
|---|---|
| Phase 4 dark launch | **Done**: deployed and verified |
| Enable the builder (runbook stage 5, AI still off) | **Go after** a second admin account exists, and with separate approval. Then run runbook §4 demos A, B and D plus the builder cross-user checks. |
| Real AI provider activation | **No-go**: needs a working credential, `AI_MODEL_PRICES`, a budget, and the race fix |
| Generated Python execution | **No-go**: needs gVisor plus validated isolation |
| Generated plugin approval and activation | **No-go**: needs gVisor, a sandbox validation pass and a stricter `plugin.version` policy |
| Phase 5 development | **Not started.** Needs your separate approval. Local design work is a go once approved. |

The Phase 5 handover is updated (`PHASE_5_HANDOVER.md` §1 and §3).

## 13. Final production closure (2026-12-25)

Owner approval: "PHASE 4 — FINAL PRODUCTION CLOSURE" (merge this documentation PR, #97, after
the checks below).

### 13.1 Checks before the documentation-only merge

| Check | Result |
|---|---|
| PR #97 is documentation only | 3 files, all under `docs/platform/` (this report, the runbook header, the Phase 5 handover) |
| Required CI | `test` and `db-test` on the final PR head (see the merge record) |
| Production health and commits | `/api/health` 200; backend `7dd8725`; frontend `releases/4d231f7dbd9d` |
| Root disk | 196 G, 97% used, 7.3 G free |
| Redeploy cost | `docs` is in `.dockerignore` and the images copy only `app`, `alembic` and `sandbox`, so a docs-only merge rebuilds from cache with no new layers; containers keep their image ids |
| Preserved | backup folder `predeploy-phase4-20261225T075934Z` (checksums verified), `evidence/`, `:rollback-phase4` and earlier rollback tags, frontend release `20124fcf5e01`, the production stash |

Decision: the redeploy is safe at 7.3 G free, because it writes no image layers. It would **not**
be safe for a code deploy, which needs about 2 GB and gives too little margin. The P0 item is
open.

### 13.2 Phase 4 final state

Phase 4 is **completed and deployed in dark-launch mode**:

* Builder, builder AI, sandbox and generated-plugin execution are all off.
* Nothing was activated, no generated code ran, and there were 0 AI calls.
* No credential or approval policy was changed. gVisor was not installed.

### 13.3 P0 storage remediation plan (proposed; nothing pruned)

Each step needs the owner's approval. Measure free space before and after every step. Never touch
backups (`/mnt/spasta-data/backups`), the production stash, `:rollback-phase4`, `:rollback`,
`:dev`, or volumes in use.

1. **Build cache** (48.6 GB, 0 in use). Run `docker builder prune --filter until=72h`. It is
   cache only, and the next build is slower. This is the largest safe gain.
2. **Dangling images** (63, untagged). Check that no container (running or stopped) uses each
   image id. Then run `docker image prune` without `-a`, so tagged images are kept.
3. **Retire old rollback generations**, with the owner's choice:
   * The candidates are `:rollback-phase3`, `:rollback-p3final` and `:running-p3final` (4 images
     each, about 3 GB unique).
   * Keep `:rollback-phase4` and the current `:rollback`.
4. **Unused volumes** (10.1 GB, 137 unattached). Inventory each volume: name, owning compose
   project, last use. Delete only volumes identified as throwaway test data. Never use
   `docker volume prune`.
5. **Unused tool images**:
   * `aureon-test-baseline:local` (1.6 GB);
   * a duplicate `node:22-bookworm`;
   * an old `mcr.microsoft.com/playwright` image.

   Remove these only after confirming nothing depends on them.
6. **Home directory.** Inactive worktrees and their `node_modules` in `/home/svskhd8/work`
   (16 G), and `~/.cache` (8 G). For the Phase 4 workstream worktrees, the branches stay on
   GitHub.
7. **Lasting fix** (a host change; the owner decides). Move Docker's data root, or the build
   cache, to the 1.8 T HDD, or grow the root volume.
8. **Guard.** Add a free-space check to `deploy.sh`: refuse to build below a threshold (for
   example 5 GB), and report it.

### 13.4 Readiness for Phase 5

See PHASE_5_HANDOVER.md §0. In short: the Phase 5 *design* can start once the owner approves.
Anything Phase 5 deploys waits for the P0 storage fix and the P1 `roles.sql` and rollback items.
Post-merge verification of this documentation redeploy is recorded in the closure message (this
file ships with that merge).
