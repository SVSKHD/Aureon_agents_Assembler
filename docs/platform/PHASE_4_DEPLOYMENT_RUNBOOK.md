# Phase 4: Deployment runbook

**Executed 2026-12-25 (stages 1-4, dark launch):** see PHASE_4_PRODUCTION_DEPLOYMENT_REPORT.md.
Stage 2 ("re-apply roles") was **deliberately skipped**: 0052 grants `builder` itself, and
`roles.sql` would widen four existing `orch`/`plugins` grants (handover B-11). Do not run
`apply-db-roles.sh` until that is fixed. Stages 5-6 need separate approval. Merging into `main` /
`dev02` *is* a production deploy (poller every minute; log `/mnt/spasta-data/logs/deploy.log`).

## 0. What a deployment changes

| Component | Change | Default after deploy |
|---|---|---|
| Migration **0052** | schema `builder` (6 tables, 1 trigger function, 3 triggers), `ai.usage` budget CHECK + `builder`, 1 approval policy (`builder.workflow`: second person, re-auth, risk high; inserted only when absent). **A second approver account is needed**: the requester cannot approve their own builder workflow. | — |
| API | `/api/v1/builder/*` (14 routes), UI module `builder` | `BUILDER_ENABLED=false` → every route but `/status` answers 503 `builder_disabled` |
| AI | builder budget `builder` | `BUILDER_AI_ENABLED=false`, `BUILDER_AI_BUDGET_USD=0` → no model call possible |
| Roles | `deploy/sql/roles.sql`: `builder` in the DML schemas + §4c (no DELETE; append-only tables) | must be re-applied after the migration |
| Frontend | Agent Builder dialog (More menu, `/builder`, `?view=builder`); no new tab | shows the `builder_disabled` state |
| Plugins | none: no catalogue change, `closure --check` exit 0, no lock entry changed | 53 active, 9 draft unchanged |
| Sandbox | none: gVisor not installed, `SANDBOX_ENABLED=false`, untrusted execution disabled | unchanged |

A deploy with the defaults is a **dark launch**: the schema and code exist, nothing is reachable
and no model can be called.

## 1. Preconditions

1. Owner approval naming the backend PR and the frontend PR.
2. CI green on both PRs; local evidence in PHASE_4_TEST_REPORT.md re-run on the final heads.
3. `python -m app.plugins.closure --check` exit 0 on the release head.
4. Production health OK (`curl -fsS http://127.0.0.1:8000/api/health`) and no unfinished graph
   run that a rollback would need to wait for.
5. Places/Phase 3 rollback protections unchanged (0052 does not touch earlier migrations; it follows Learning Studio 0051).

## 2. Backups (before merging)

The scheduled `scripts/ops/backup.sh` dumps only `OWNED_SCHEMAS` (core audit ai agents trading
dhan mt5 github spasta): it does **not** include `orch`, `plugins`, `places` or `builder`
(pre-existing on c9c6beb; see PHASE_5_HANDOVER.md). So take a **full** dump, as Phase 3 did:

```
TS=$(date -u +%Y%m%dT%H%M%SZ); D=/mnt/spasta-data/backups/predeploy-phase4-$TS
mkdir -p "$D"
docker exec private-ai-postgres-1 pg_dump -Fc -U spasta -d spasta > "$D/spasta-full.dump"
docker exec private-ai-postgres-1 pg_dumpall -U spasta --globals-only > "$D/globals.sql"
(cd "$D" && sha256sum * > SHA256SUMS)
```

Tag the running images for rollback (do not delete earlier tags such as `:rollback-phase3`,
`:rollback-p3final`, `:running-p3final`):

```
for i in $(docker images --format '{{.Repository}}:{{.Tag}}' | grep '^aureon-.*:latest$'); do
  docker tag "$i" "${i%:latest}:rollback-phase4"; done
```

## 3. Stages

1. Merge the backend PR into `main` (owner). The poller deploys: `migrate` (0052) runs before the
   API starts. Watch `deploy.log` for `backend OK <sha>`.
2. Re-apply roles: `scripts/ops/apply-db-roles.sh` (no passwords = keep them). Verify:
   `has_table_privilege('aureon_app','builder.requirements','DELETE')` is false and
   `... 'builder.workflow_proposals','UPDATE'` is true.
3. Verify the dark state: `/api/v1/builder/status` → `enabled=false`, `ai_block` set,
   `sandbox.available=false`; `/api/v1/builder/requirements` → 503.
4. Merge the frontend PR into `dev02` (owner). Verify the dialog opens from the More menu and shows
   the disabled state; the six tabs are unchanged.
5. (Separate approval) set `BUILDER_ENABLED=true`. AI stays off. Run the production validation
   below with a real admin and a second admin.
6. (Separate approval, after a working credential) AI activation: price the model in
   `AI_MODEL_PRICES`, set `BUILDER_AI_BUDGET_USD` > 0, `BUILDER_AI_ENABLED=true`.

## 4. Production validation (after stage 5)

1. Demo A: a product-comparison requirement with `products_csv` → `reuse_workflow`, proposal
   `mode=reuse` valid, run succeeds, 0 `ai.usage` rows for the correlation id.
2. Demo B: compose → submit → the **other** admin approves with password → published → two runs
   with different CSVs succeed → `/usage` execution calls 0.
3. Demo D: `ai_mode=off` gap → structured gap report; `mode=ai` → 409 `ai_refused`, a `blocked`
   `builder.ai_calls` row, no `ai.usage` row.
4. Cross-user: a second user gets 404 on the first user's requirement, proposal and plugin
   proposal ids.
5. No generated plugin registration in production in Phase 4 (it would stop at
   `sandbox_validation_pending`; activation is not approved).

## 5. Rollback

- Code: re-tag `:rollback-phase4` images to `:latest` and restart the stack the same way the
  Phase 3 runbook does, or revert the merge commit on `main` (the poller redeploys).
- Database: `alembic downgrade 0051` (as the migrator; 0051 is Learning Studio, which stays). With builder rows it moves the six tables
  and the trigger function into `aureon_rollback_kept` (as `builder_*`, PUBLIC revoked) instead
  of dropping them, removes only the policy it inserted (`builder.workflow`), and keeps the
  budget CHECK `NOT VALID` while builder `ai.usage` rows exist.
  * The 7 foreign keys that leave `builder` (to `core.users`, `orch.workflows` and `ai.usage`)
    are recorded in `aureon_rollback_kept.builder_external_fks` and dropped. So kept data pins
    nothing, and a further downgrade still works.
  * Re-upgrading to 0052 restores the same rows (md5-identical in
    `tests/test_builder_migration_db.py`) and re-adds those keys, validated.
  * If referenced rows were deleted in between, a key comes back `NOT VALID` (it holds for new
    rows) and the upgrade logs a warning.
- Do not delete production images, volumes, backups or rollback artifacts.

## 6. Not part of this deployment

gVisor installation, enabling the sandbox launcher, untrusted plugin execution, generated plugin
activation, Phase 5.
