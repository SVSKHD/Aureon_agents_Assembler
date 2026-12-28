# Database-aware deployment rollback (Phase 5, handover B-13)

`scripts/deploy.sh` rolls a failed backend release back. Before Phase 5 it re-tagged the images
only.

After a migration that is not enough:
* every Aureon service waits for the `migrate` service;
* the old image's `migrate` meets a revision it does not know and fails;
* the "rollback" then leaves the stack down (exit 2).

## What happens now

1. **Before `migrate`**, the deploy records the database revision with the new image's
   read-only `migrate --check`. It goes to deploy.log and to `db_revision_before` in the phases
   file.
2. A failure **before** `migrate` (fetch, validation, build) rolls back the images and the
   checkout, as before. The database was never touched.
3. A failure **after** `migrate` started: the deploy reads the revision again, with the new
   image still tagged `:dev`, before anything else changes.

   | Database revision | What the deploy does | Exit |
   |---|---|---|
   | unchanged (e.g. migrate failed; Postgres rolls a failed upgrade back) | images and checkout rolled back | 1 (or 2 if the old release is unhealthy too) |
   | moved, and **every** migration crossed declares `ROLLBACK_SAFETY = "keep_data"` | `migrate --downgrade-to <before>`, verified, then images and checkout rolled back | 1 / 2 |
   | moved, and any migration crossed is unmarked, irreversible or unknown | **BLOCKED**: nothing is downgraded, re-tagged or reset | **4** |
   | the revision before or after cannot be read, or the downgrade fails or lands elsewhere | **BLOCKED** | **4** |

4. **Exit 4:**
   * the poller logs `ROLLBACK BLOCKED after a database migration, needs the owner`;
   * the deploy record shows it as failed, not rolled back;
   * the poller does not retry that SHA (`.failed-backend`);
   * stage `rolling_back` is `failed`, with the reason, and the phases file has
     `rollback_blocked=<reason>`.

A destructive downgrade is **never** run automatically (owner decision, 2026-12-26).

**The release that brings this script is deployed by the older one.** Its automatic rollback would leave the
API down after a migration. Deploy that release with the new script by hand
([deploy-automation](../deploy-automation.md), "A release that changes `deploy.sh`").

## Marking a migration `keep_data`

Opt in only when all of this is true:

* the downgrade keeps every row: it moves new data aside (e.g. to the `aureon_rollback_kept`
  schema, as 0045–0052 do) instead of dropping it, and a re-upgrade restores it;
* the previous release works on the downgraded schema;
* a DB test runs the downgrade with data in place and checks the rows survive.

```python
revision = "0060"
down_revision = "0059"
ROLLBACK_SAFETY = "keep_data"
ROLLBACK_TESTED_BY = "tests/test_<name>_migration_db.py"
```

* `tests/test_migrate_rollback_plan.py` fails if a migration claims `keep_data` without an
  existing `*_db.py` test named in `ROLLBACK_TESTED_BY`.
* Migrations 0001–0055 are unmarked, so any deploy that crosses them blocks. That is
  deliberate: nobody has verified their downgrades for an unattended rollback.

## When a rollback is blocked (owner runbook)

1. Read the reason:
   ```
   grep -a "ROLLBACK BLOCKED\|database:" /mnt/spasta-data/logs/deploy.log | tail
   ```
   It names the migrations that are not keep_data.
2. The failed release is still in place, on the new schema. Decide one of these:
   * **Fix forward**: merge a fix; the next deploy runs normally.
   * **Manual downgrade**, after a fresh backup (`scripts/ops/backup.sh`):
     ```
     docker compose run --rm --no-deps -T migrate alembic downgrade <before>
     ```
     Then roll the images back by hand (`aureon-agentic:rollback` → `:dev`, `git reset` to
     the last good SHA in `.deployed-backend`, `docker compose up -d`). A second deploy attempt
     overwrites `:rollback` with the failed release: keep the good images under a tag of their own
     before a release.
   * **Restore** the pre-deploy backup (`scripts/ops/restore.sh`), if data must go back too.
3. To retry the same SHA, remove `/mnt/spasta-data/logs/.failed-backend`.

## Commands (new image)

```
python -m app.workers.migrate --rollback-plan 0054   # read-only; JSON after "=== aureon rollback plan ==="
                                                     # exit 0 = automatic allowed, 5 = blocked
python -m app.workers.migrate --downgrade-to 0054    # re-checks the plan, refuses (5) unless
                                                     # automatic, verifies the result
```
