# Migration coordination: concurrent sessions, one Alembic head, one production

Several sessions (people and agents) work on Aureon at once. On 2026-12-26, two branches both
created migration `0055`, and the second had to be renumbered after the first was deployed. This
page describes the guard rails that stop that from reaching production. They extend the existing
deploy path, which stays the only one: a merge to `main` runs `scripts/ops/deploy-poll.sh`, which
runs `scripts/deploy.sh` under its flock. Nothing here deploys anything.

| Need | Where |
|---|---|
| One valid Alembic head, linear chain, names match revisions | `scripts/ci/check_migrations.py` (CI `test` job, `deploy.sh`) |
| Compatible with the latest `main` before merge | CI step "Migrations against the latest main and open PRs" (`--base origin/main`) |
| Conflicting revisions across open PRs | Same step, `--open-prs`: another open PR adding the same number as a *different* file fails the PR |
| Shared reservation of numbers | `scripts/dev/migration_registry.py` (branch `migration-registry`) |
| Serialized production deploys, deployment lock | Existing: `deploy-poll.sh` + the `flock` in `deploy.sh` (`.deploy-backend.lock`) |
| No migration fork can reach `alembic upgrade` | `deploy.sh` `validate_checkout` runs the checker, exit 3, nothing changed |
| Notice that another session changed production | `deploy.sh` writes `production-backend.json` + `production-changes.log`; `scripts/dev/prod_status.py` compares it with your branch |

## Rules the check enforces

- Every file in `alembic/versions` is `YYYYMMDD_NNNN_slug.py`, and its `revision` is `NNNN`.
- Each revision appears once, and `down_revision` is a single revision: no merge migrations and no
  forks. There is exactly one root and one head.
- With `--base origin/main`:
  - every migration on main is present here, unchanged (applied migrations are immutable);
  - the first new migration follows main's head;
  - every new number is greater than main's head.
- With `--open-prs`, it compares this branch with every other open PR:
  - another open PR that adds the same revision under another file name, or with other content,
    is a collision;
  - the identical file in several PRs is the same migration (a stacked PR series), so it passes.

The CI step runs in the `test` job. That job is the deploy poller's CI gate, so a commit on `main`
that fails the rule is never deployed, even if it was merged around the PR check.

## Working on a migration

1. Reserve a number before writing the file:

       python3 scripts/dev/migration_registry.py next --slug budget_limits --repo SVSKHD/Aureon_agents_Assembler

   The number is one more than the highest of: main's head, every reservation and every
   migration an open PR adds. The reservation is a commit on the `migration-registry` branch. If
   two sessions reserve at once, one push is rejected and that session recomputes and retries, so
   the two never get the same number. The tests show this with six concurrent sessions. The
   branch is never deployed: the poller follows `main` and `dev02` only.
2. Before pushing, and again before asking for a merge:

       python3 scripts/ci/check_migrations.py --base origin/main
       python3 scripts/dev/prod_status.py

   `prod_status.py` exits 3 when production (or `main`, away from the server) has commits that your
   branch lacks. It lists those commits, the migrations production has that you don't, and any
   number collision. Rebase, then renumber after the new head.
3. Optional: run `git config core.hooksPath scripts/dev/hooks` to install the pre-push hook. It runs
   both checks on every push.
4. After the merge, run `migration_registry.py prune` to drop the reservations that are now on
   main. Run `release NNNN` to give a number back.

## What production runs

After every healthy deploy, `deploy.sh` writes `$OPS_STATUS_DIR/production-backend.json`
(default `/mnt/spasta-data/ops-status`, mode 644). It contains:

- `sha` and `previous_sha`;
- the PR number, read from the merge commit;
- `migration_head`;
- `deployed_at`.

It also appends one line to `production-changes.log`. Neither file holds any secret. Writing them
is best effort and never fails a deploy.

## Owner decisions (not done by this change)

- **Create the registry branch** once: `python3 scripts/dev/migration_registry.py init`. It needs
  push access and creates `migration-registry` on GitHub.
- **Branch protection on `main`:**
  - "Require branches to be up to date before merging";
  - require the `test` check.

  With these, the latest-main check runs against the main that the merge actually lands on.
  Without them, a PR whose check passed before another merge can still merge stale. The
  `deploy.sh` preflight and the CI run on `main` then stop it from deploying, but `main` would
  need a fix-forward.
