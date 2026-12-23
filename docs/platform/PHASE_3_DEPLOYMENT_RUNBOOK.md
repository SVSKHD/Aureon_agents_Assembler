# Phase 3: deployment runbook

**Status: not deployed.** Every step below needs the owner's explicit approval.
- Merging to `main` (backend) or `dev02` (frontend) **is** a production deploy: the auto-deploy poller runs every minute.
- Do not `git stash` in any worktree. The production deploy stash `stash@{0}` must stay intact.

## 0. What changes in production

| Area | Change | Default after deploy |
|---|---|---|
| Database | migrations **0045 → 0047 → 0049** (from 0044); all additive, and each has a tested downgrade | applied by the `migrate` one-shot |
| Backend image | Phase 3 code; `google-re2`, `jsonschema`; `sandbox/seccomp.json` baked in | rebuilt by deploy |
| Worker | graph engine (`GraphPool`) next to the unchanged `legacy_pass`; joins the internal `aureon-sandbox` network | orchestrator worker keeps running |
| Plugins | 49 → 54 versions. Four new built-in 1.1.0 versions use the RE2 regex engine and are active. `orch.freefall.task.cancel@1.1.0` is **draft**. Closure checksums are recorded once, for all 45 built-ins, at the first sync (verified on a fresh PG17) | 41 → 45 active; the 8 existing drafts stay draft (9 drafts in total) |
| Sandbox | `sandbox-launcher` service behind profile `sandbox`; `SANDBOX_ENABLED=false` | **off** |
| Retention | `runtime_retention` scheduler job; `RETENTION_CLEANUP_ENABLED=false` | **off** |
| API | `/api/v1/runtime/*`; plugin lifecycle and import endpoints (admin + CSRF) | live |
| Frontend | the Astra runtime workspace | live after the `dev02` merge |

## 1. Preconditions

1. CI is green on the PR: `test` on PG17, ruff, `closure --check`, `closure --check-distributions`, and the OpenAPI export. Branch protection on `main` stays as it is: the `test` check is required, a PR is required, and `enforce_admins` is on.
2. **Resource check.** At least 15 GB free on `/` (the image build cache is large), load below 4, and all `aureon-*` containers healthy.
3. **Backups**, in a new directory `/mnt/spasta-data/backups/predeploy-phase3-<UTC>/`:
   - `pg_dump -Fc` of the aureon database, using the read-only/migrator role, as in the Phase 1/2 deploy;
   - `git rev-parse HEAD` of the prod checkout, plus copies of `.env` and `compose.override.yaml`;
   - a tag of the current API image: `docker tag aureon-agentic:<current> aureon-agentic:rollback-phase3`.
4. **Rollback rehearsal on a restored dump** (done 2026-12-23 on the `predeploy-phase3-20261223T094718Z` dump; see `PHASE_3_DEPLOYMENT_REPORT.md`):
   - restore the dump into a throwaway PG17 with the real roles (`aureon_migrator`, `aureon_app`);
   - run `alembic upgrade head`, then `alembic downgrade 0044`, then `alembic upgrade head`;
   - check the grants of `orch.control_requests`, `orch.side_effects`, `plugins.artifacts` and `plugins.lifecycle_requests`.
5. **Confirm `stash@{0}` is intact**: `git stash list` in the prod checkout.

## 2. Stage 1: backend

1. Merge the backend PR to `main`. The poller deploys it: build, `migrate` (0045, 0047, 0049), then a restart.
2. **Watch:**
   - `docker compose logs migrate` shows the three upgrades;
   - the API becomes healthy, then the scheduler, then `orchestrator-worker`.
3. **Validate:**
   - `GET /api/v1/health`: green;
   - `alembic current` (in a `migrate` run) shows `0049 (head)`;
   - logs contain `plugin_catalogue_synced` with `conflicts: 0`;
   - logs have no `plugin_version_conflict`; `plugin_dependency_drift` only as a warning, if any;
   - every built-in is active and executable: run Phase 2 demo 1 (zero tokens);
   - `GET /api/v1/runtime/runs` as admin returns 200;
   - publish and run `demo.products_parallel` (v2): it succeeds, adds 0 `ai.usage` rows, and `budget_used.ai_calls = 0`;
   - run one legacy sequential task: its behaviour is unchanged;
   - `SELECT count(*) FROM plugins.plugin_versions WHERE lifecycle='draft'` gives 9 (the 8 existing plus the cancel plugin);
   - nothing was activated.
4. **Stop at any failure** and roll back (section 5).

## 3. Stage 2: frontend

1. Merge the Astra PR to `dev02`.
2. Open the runtime workspace on desktop and mobile. Runs, the DAG and step details must show real data. Controls must succeed and show replay notices.

## 4. Sandbox (optional, separate approval)

Not part of the default deploy.
1. **Recommended first: install gVisor.** Follow `PHASE_3_GVISOR_RUNBOOK.md` (host checks, apt install of `runsc`, one `daemon.json` key, `systemctl reload docker` with no container restart, verification, rollback). It needs sudo and the owner's separate approval.
2. **Build and pin the image.** Run `docker build -f sandbox/Dockerfile -t aureon-sandbox:<tag> .`, then set `SANDBOX_IMAGE=aureon-sandbox@sha256:<digest>`.
3. **Set the launcher environment in `.env`:**
   - `SANDBOX_LAUNCHER_TOKEN`: 48+ random characters, never committed;
   - `DOCKER_SOCKET_GID`: from `stat -c %g /var/run/docker.sock`;
   - `SANDBOX_LAUNCHER_URL=http://sandbox-launcher:8088`.
4. **Enable it.** Add `sandbox` to `COMPOSE_PROFILES`, set `SANDBOX_ENABLED=true`, then `docker compose up -d sandbox-launcher orchestrator-worker`.
5. **Validate:**
   - `/v1/health` on the launcher, through the worker network;
   - the security demo E: run `SANDBOX_TEST_DOCKER=1 pytest -m sandbox tests/test_sandbox_docker.py` against the pinned image;
   - no container labelled `aureon.sandbox=1` remains.

## 5. Rollback

1. **Frontend:** revert the merge commit on `dev02`; the poller redeploys it.
2. **Backend code:** revert the merge on `main`. If the build is broken, retag `aureon-agentic:rollback-phase3` and `docker compose up -d`.
3. **Database:** `docker compose run --rm migrate alembic downgrade 0044`. The downgrade maps the new enum values back:
   - `pending_approval` → `validated`;
   - `stop` → `external_write`;
   - `uncertain` / `cancelled` → `failed`;
   - `max_attempts` > 5 → 5.

   It drops the Phase 3 tables. **This deletes the side-effect ledger, control requests and artifacts**, so export them first if any graph run happened.
4. **Last resort:** restore the pre-deploy dump, as in the Phase 1/2 procedure.

   **After a downgrade and a later re-upgrade (tested 2026-12-23 on the rehearsal copy):**
   0045's downgrade drops `orch.workflow_versions.schema_version`, `plan` and `plan_sha256`.
   On re-upgrade, existing v2 versions read as `schema_version = 1` with no plan, and starting
   them fails (`plan_missing`, or a v1 validation error). The rows are immutable (trigger
   `workflow_versions_immutable`), so repair them as the database superuser:

   1. In the API container, recompile each affected version with `workflows.compile_v2(db,
      WorkflowDefinitionV2.model_validate(definition), settings=...)`, where `definition->>
      'schema_version' = '2'` and `plan IS NULL`. Emit one `UPDATE ... SET schema_version = 2,
      plan = '<plan json>'::jsonb, plan_sha256 = '<sha>' WHERE workflow_id = ... AND version =
      ...` per row.
   2. Apply the updates as `spasta`, in one transaction:
      `BEGIN; ALTER TABLE orch.workflow_versions DISABLE TRIGGER workflow_versions_immutable;
      <updates>; ALTER TABLE orch.workflow_versions ENABLE TRIGGER workflow_versions_immutable; COMMIT;`
   3. Start one run per repaired workflow to confirm.
5. **Sandbox only:** remove `sandbox` from `COMPOSE_PROFILES`, set `SANDBOX_ENABLED=false`, then `docker compose up -d`.

## 6. Outstanding operational debt

- **TD-07:** the server-side CI gate needs sudo and is still outstanding.
- **gVisor** is not installed (section 4.1).
- **Retention** stays disabled until the owner sets the retention windows: `PLUGINS_EXECUTION_RETENTION_DAYS`, `ORCH_TASK_RETENTION_DAYS`.
