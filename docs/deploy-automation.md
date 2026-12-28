# Deploy automation

Every merge to `main` (this repo) or `dev02` (ASTRA-FRONTEND) is built and deployed on the
Spasta server within about a minute, with no inbound ports and no GitHub runner on the box.

## How it works

```
GitHub (merge)                 server (pulls; nothing pushes to it)
  main / dev02  <── git ls-remote, every 60 s ── aureon-deploy.timer
                                                   └─ scripts/ops/deploy-poll.sh
                                                        ├─ backend:  scripts/deploy.sh
                                                        └─ frontend: ASTRA-FRONTEND/scripts/deploy.sh
```

- **Pull, not push.** `aureon-deploy.timer` (systemd, user `svskhd8`, group `docker`) runs
  `scripts/ops/deploy-poll.sh` every minute. It reads each branch head with `git ls-remote`
  (both repos are public: no credentials on the server) and compares it with the last good
  deploy (`/mnt/spasta-data/logs/.deployed-{backend,frontend}`). A moved branch runs that
  repo's `scripts/deploy.sh`.
- **Why no self-hosted runner.** Both repos are public. A runner on the server would run as a
  docker-group user (root-equivalent, can read `.env`), and a fork PR can edit the workflow
  file to target it. With the poller, only code that is already merged runs on the server.
- **CI** (`.github/workflows/ci.yml` in both repos) runs lint and tests on GitHub-hosted
  `ubuntu-latest`, on every pull request and push. It deploys nothing.
- **Deploy history in Spasta.** Each deploy is an agent run of the `deployer` agent
  (`python -m app.workers.deploy_record`, run in a one-shot api container): task
  `deploy:backend` / `deploy:frontend`, `details` = target, SHA, previous SHA, log path,
  `rolled_back`. It shows in the agent monitor (`GET /api/agents`) and, next to the GitHub
  Actions CI runs, in the Actions monitor (`GET /api/v1/github/actions/monitor`, the
  "Deploys and CI" card of the control center's Actions module; docs/20). Recording is best effort:
  if the DB or image is unavailable the deploy still runs (logged as "not recorded").

### Backend: `scripts/deploy.sh`

1. `flock` on `/mnt/spasta-data/logs/.deploy-backend.lock` (a second deploy waits).
2. `git fetch` + `git reset --hard origin/main`. Untracked server files (`.env`,
   `.env.migrate`, `compose.override.yaml`, `scripts/ops/ops.env`) are never touched; local
   edits to tracked files are stashed under a named stash first.
3. `aureon-agentic:dev` (and `aureon-coding:dev`, `aureon-imaging:dev`, `aureon-music:dev`) are
   tagged `:rollback`. The profile workers are only built and updated when the server's `.env`
   names them in `COMPOSE_PROFILES` (this server: `COMPOSE_PROFILES=coding,imaging,dhan,music`).
   Without it, they keep running their old image after a deploy (or, like `music-worker` before
   2026-12-19, are never started at all). A profile worker that uses Postgres must also be
   listed in the server's `compose.override.yaml` with the `spasta-db` network, or it cannot
   resolve `private-ai-postgres-1` (`socket.gaierror: [Errno -3]`).
4. `docker compose build`, `docker compose run --rm migrate` (upgrade, then it verifies the
   recorded revision is head), then `python -m app.workers.migrate --check` (read-only; exit 3
   = migrations pending, 4 = diverged: the database records a revision this build lacks).
   Only then `docker compose up -d`. A build is skipped when verified images of exactly this commit
   exist ("Prebuilt images" below).
5. Up to 60 s (`DEPLOY_READY_SECONDS`) for `GET /api/health/ready` to pass twice in a row
   (`READY_PASSES`). A pass is HTTP 200 **and** a JSON body with `"status": "ready"` and every
   check `"ok": true`; a 2xx alone (a proxy page, a half-started app) is not a pass (V1.6.1).
6. On failure after `migrate` ran, the database comes first (Phase 5,
   [PHASE_5_DEPLOYMENT_ROLLBACK](platform/PHASE_5_DEPLOYMENT_ROLLBACK.md)):
   * unchanged revision: carry on below;
   * only `keep_data` migrations crossed: they are downgraded with the new image and
     verified;
   * otherwise: **exit 4, rollback BLOCKED**. Nothing is downgraded, re-tagged or reset, and
     the owner decides.

   Then: `:rollback` → `:dev`, `git reset --hard <previous SHA>`, `up -d`. Exit 1 when
   the rollback is healthy again, **exit 2 when the rollback is unhealthy too** (needs a
   human). The last-good marker (`.deployed-backend`) is only written by a promoted release.
   The failed SHA is remembered (`.failed-backend`) and not retried until the next commit;
   the deployer run is recorded as rolled back only for exit 1.
   Exit 3: the deploy failed before anything changed (fetch / validation); the running release
   is untouched. Every stage is reported live to the Deploys dashboard (docs/33-deploy-progress.md).

Every deploy is also recorded for the DevOps dashboard with its phase timestamps, health
verification and rollback outcome (`.deploy-backend.phases`, docs/32-devops-monitoring.md).

Migrations are additive (project rule), so the previous image runs on the new schema. Deploys
never touch Postgres data, `.env` or `TRADING_LIVE_ENABLED` / `PHASE_G_APPROVED`.

### Frontend: `ASTRA-FRONTEND/scripts/deploy.sh`

1. `flock`, `git fetch` + `git reset --hard origin/dev02` of `/srv/projects/ASTRA-FRONTEND-dev02`
   (`FRONTEND_DIR` / `FRONTEND_BRANCH`, defaults in `scripts/ops/deploy-poll.sh`).
2. A clean `git archive` of that commit, plus the server-local `.env.production`, is built in a
   `node:22-alpine` container as `svskhd8`: `pnpm install --frozen-lockfile && pnpm build`
   (which runs `verify`: format, stylelint, type-check, vitest). No Node on the host.
3. `dist/` → `/srv/www/spasta/releases/<sha>` (copied to `<sha>.tmp`, then `mv`).
4. Atomic swap: a new symlink renamed over `/srv/www/spasta/current` (`mv -T`).
5. `sudo -n /usr/sbin/nginx -s reload` (one sudoers line; nginx serves the new files without
   it, so a missing entry is only a warning).
6. Smoke check through nginx (`Host: spasta.online` on 127.0.0.1:8088): the live
   `index.html` must be the new one, else the old symlink comes back and it exits 1.
7. The newest 5 releases are kept.

## One-time install (sudo)

```bash
# nginx reload without a password, for the frontend swap (exactly this command, nothing else):
echo 'svskhd8 ALL=(root) NOPASSWD: /usr/sbin/nginx -s reload' | sudo tee /etc/sudoers.d/spasta-deploy
sudo chmod 440 /etc/sudoers.d/spasta-deploy && sudo visudo -cf /etc/sudoers.d/spasta-deploy

# the poller
sudo cp /opt/private-ai/aureon/deploy/systemd/aureon-deploy.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now aureon-deploy.timer
systemctl list-timers aureon-deploy.timer
```

## Operating it

| What | How |
| --- | --- |
| Watch | `tail -f /mnt/spasta-data/logs/deploy.log`, `journalctl -u aureon-deploy -f`, Spasta agent monitor → `deployer` |
| Deploy now (backend) | `/opt/private-ai/aureon/scripts/deploy.sh` (`--force` to redeploy the same commit) |
| Deploy now (frontend) | `/srv/projects/ASTRA-FRONTEND/scripts/deploy.sh` (`--force` likewise) |
| Poll now | `sudo systemctl start aureon-deploy.service` |
| Pause | `touch /mnt/spasta-data/logs/DEPLOY_PAUSED` (no sudo), or `sudo systemctl stop aureon-deploy.timer` |
| Resume | `rm /mnt/spasta-data/logs/DEPLOY_PAUSED`, or `sudo systemctl start aureon-deploy.timer` |
| Roll back frontend | `/srv/projects/ASTRA-FRONTEND/scripts/deploy.sh --rollback` (previous release; instant) |
| Roll back backend | **Only when the release had no migration**: revert the commit on GitHub and merge (deploys in ~1 min). With a migration the older release cannot start on the newer database: downgrade first ([runbook](platform/PHASE_5_DEPLOYMENT_ROLLBACK.md)). Urgently, without a migration: `touch .../DEPLOY_PAUSED`, then `git -C /opt/private-ai/aureon reset --hard <good sha> && docker tag aureon-agentic:rollback aureon-agentic:dev && docker compose up -d` |
| Retry a failed commit | `rm /mnt/spasta-data/logs/.failed-<target>` or run its `deploy.sh --force` |

### Prebuilt images

A build writes hundreds of MB to the SSD. OpenSEO shares it and stops itself when its storage answers too
slowly. `deploy.sh` therefore uses `aureon-agentic`, `aureon-coding`, `aureon-music` (every image this server
builds) with the tag `rel-<first 12 characters of the commit>` when each exists and has that commit as its
label `org.opencontainers.image.revision`. Otherwise it builds, as before.

`touch /mnt/spasta-data/logs/DEPLOY_PREBUILT_ONLY` makes it refuse a commit without such images: exit 3,
nothing changes, and the poller does not try that commit again until `.failed-backend` is removed.

### A release that changes `deploy.sh`

The poller starts the `deploy.sh` that is already on the server, so a correction in it helps only from the
next release on. To use the new one at once, keep `DEPLOY_PAUSED` and run it by hand:

```
cd /opt/private-ai/aureon && git fetch origin main
git show origin/main:scripts/deploy.sh > scripts/.deploy-next.sh
bash scripts/.deploy-next.sh; echo "exit $?"; rm scripts/.deploy-next.sh
```

The deploy monitor has no entry for such a run.

A rollback by hand leaves `origin` ahead of the server. The poller does not redeploy the same
commit (it compares with the last *deployed* SHA), but the next merge deploys everything up to
it, bad commit included, so revert it on GitHub as well.

Migration numbering across concurrent branches, the deploy-time migration preflight and the
`production-backend.json` record: [ops/migration-coordination.md](ops/migration-coordination.md).
