# Phase 1 stabilization runbook

Branch `fix/phase1-stabilization` (based on `main` 01ee9ae). Nothing here has been deployed,
migrated or activated. Each section is independent; apply them in the order given. Every
command runs on the Spasta server in `/opt/private-ai/aureon` (the production checkout,
symlink of `/srv/projects/Aureon_agents_Assembler`) unless stated otherwise.

Labels: **VERIFIED** = read in code / observed on the server on 2026-12-22;
**PROPOSED** = a step for the operator, not yet run.

| # | Change | Needs | Activation |
|---|---|---|---|
| 1 | Durable backtests (migration **0040**, leases + stale sweep) | merge + normal deploy | automatic with the deploy (migrate runs on `up`) |
| 2 | Registry write failures observable | merge + deploy | automatic |
| 3 | `trading.ai_analyses.model` = model that answered | merge + deploy | automatic |
| 4 | Repo `scripts/ops/deploy-poll.sh` = installed copy (dev02) | merge | none (installed copy already runs) |
| 5 | `orchestrator-worker` compose service, profile `orchestrator` | merge + deploy | `.env` COMPOSE_PROFILES (owner approval) |
| 6 | Coding worker heartbeat says "no model" | merge + deploy | automatic |
| 7 | Research worker back in production | merge + deploy | `.env` COMPOSE_PROFILES (owner approval) |

## 0. Before anything (PROPOSED)

```bash
cd /opt/private-ai/aureon
git status --short                          # must be clean (untracked .env* are expected)
git log --oneline -1                        # the deployed SHA, for rollback
docker compose ps --format '{{.Name}} {{.Image}} {{.Status}}'
docker compose run --rm --no-deps -T migrate python -m app.workers.migrate --check   # exit 0 = at head (0039)
scripts/ops/backup.sh                       # fresh DB backup before migration 0040
```

Deploy is the normal path: merge the PR to `main`; `aureon-deploy.timer` runs
`deploy-poll.sh` → `scripts/deploy.sh` (build → `docker compose run --rm migrate` →
`migrate --check` → `up -d` → readiness wait → automatic image rollback on failure).
Manual equivalent: `scripts/deploy.sh --force`.

## 1. Durable backtests — migration 0040

**What (VERIFIED in the branch).**
- `alembic/versions/20261222_0040_backtest_leases.py`: `trading.backtest_runs` gains
  `lease_owner varchar(64)`, `lease_expires_at timestamptz`, `heartbeat_at timestamptz`,
  `attempts int not null default 0` (+ check `attempts >= 0`) and the partial index
  `ix_trading_backtest_runs_running_lease (lease_expires_at) WHERE status='running'`.
  Additive: no status values change, the previous image keeps working on the new schema.
- `app/services/research.py`: `claim_backtest` (FOR UPDATE SKIP LOCKED + lease + attempts),
  `renew_backtest_leases`, `recover_stale_backtests` (expired lease → `queued` while attempts
  < `BACKTEST_MAX_ATTEMPTS`, else `failed` with `error` starting `lease_expired`; `running`
  rows with no lease, i.e. claimed before 0040, count as expired once older than the lease),
  `release_backtests` (graceful stop; does not spend an attempt), and `run_backtest` writes its
  result only while the lease is still its own (`lease_lost` otherwise, no trades written).
- `app/workers/research.py`: unique worker id per process start; sweep on start and every
  `BACKTEST_LEASE_SECONDS/3`; renews held leases; claims one run at a time (was: up to the lane
  queue size, which left many rows `running` that were only waiting); releases held runs on
  SIGTERM. Heartbeat details of agent `backtest`: `worker_id`, `recovered_requeued`,
  `recovered_failed`, `lease_errors`, `lease_lost`.
- Settings (defaults, no `.env` change needed): `BACKTEST_LEASE_SECONDS=300`,
  `BACKTEST_MAX_ATTEMPTS=2`. API `BacktestRunOut` adds `attempts`, `lease_expires_at`.

**Ordering caveat (VERIFIED 2026-12-22).** The deploy does not recreate `aureon-research`
(profile `research` is not in `COMPOSE_PROFILES`), so after this deploy the *old* research
container keeps running pre-0040 code: it still claims backtests without a lease and runs no
stale sweep. Durability takes effect only after section 7 recreates the research worker.
Until then the fix is in the schema and code but not in the running worker.

**Deploy (PROPOSED).** Normal deploy applies 0040 (the `migrate` one-shot). Manual:

```bash
docker compose build --quiet
docker compose run --rm migrate                      # alembic upgrade head → 0040
docker compose run --rm --no-deps -T migrate python -m app.workers.migrate --check
docker compose up -d
```

**Health checks.**

```bash
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select version_num from alembic_version"                                  # 0040
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select column_name from information_schema.columns
    where table_schema='trading' and table_name='backtest_runs'
      and column_name in ('lease_owner','lease_expires_at','heartbeat_at','attempts')"   # 4 rows
# No run stuck: every running run has a live lease (expect 0)
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select count(*) from trading.backtest_runs where status='running'
     and (lease_expires_at is null or lease_expires_at < now())"
# Recovery activity, once the research worker runs (section 7)
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select details->>'worker_id', details->>'recovered_requeued', details->>'recovered_failed',
          details->>'lease_errors' from agents.agents where id='backtest'"
docker logs --since 1h aureon-research 2>&1 | grep -E 'backtest_lease_(expired|lost)|backtest_lease_maintenance_failed'
```

Restart drill (after section 7): queue a backtest from the UI, `docker restart aureon-research`
while it runs; the run returns to `queued` at once (graceful release) and completes; with
`docker kill aureon-research` it is requeued by the sweep within `BACKTEST_LEASE_SECONDS`.

**Rollback.** Code: `git revert <merge-sha>` on main (or `scripts/deploy.sh` image rollback);
the old image runs fine on 0040. Schema only if required (drops lease history, keeps runs):

```bash
docker compose run --rm migrate alembic downgrade 0039
docker compose run --rm --no-deps -T migrate python -m app.workers.migrate --check   # must then run the 0039 image
```

Do not downgrade while a 0040 image is running (it selects the new columns).

## 2. Registry monitoring writes

**What (VERIFIED).** `app/agents/registry.py`: every write (`register`, `heartbeat`,
`mark_stopped`, `start_run`, `finish_run`, `record_run`, `log`) that fails is logged as
`agent_registry_write_failed` (op, agent, error class — never the message) and counted on the
registry; the error is still raised, so callers keep their best-effort handling and nothing
becomes blocking. Every heartbeat that succeeds adds
`details.registry_write_failures = {total, by_op, last_error, last_failed_at}` (absent while
nothing failed).

**Health checks.**

```bash
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select id, details->'registry_write_failures' from agents.agents
    where details ? 'registry_write_failures'"                    # normally no rows
docker compose logs --since 1h 2>&1 | grep agent_registry_write_failed | tail
```

**Rollback.** `git revert`; no schema involved.

## 3. AI analysis model

**What (VERIFIED).** `app/agents/research/ai.py`: `AiAnalysis.model` = `res.message.model`
(the model id in Claude's response), falling back to `AI_MODEL_MAIN` only if empty. Existing
rows are unchanged. Note: `ai.usage.model` still records the *requested* model
(`app/ai/gateway.py` `call()`); left as is (pricing is per requested model) — see report.

**Check.** `select model, created_at from trading.ai_analyses order by created_at desc limit 5;`
**Rollback.** `git revert`.

## 4. Deploy poller follows dev02

**What (VERIFIED).** `scripts/ops/deploy-poll.sh` is now byte-identical to the installed
`/usr/local/libexec/aureon/deploy-poll.sh` (frontend default `/srv/projects/ASTRA-FRONTEND-dev02`
on `${FRONTEND_BRANCH:-dev02}`, worktree-safe `git rev-parse --is-inside-work-tree`, frontend
deploy gets `SPASTA_WEB_ROOT=/srv/www/spasta SMOKE_HOST=spasta.online DEPLOY_BRANCH DEPLOY_TAG=frontend`).
`deploy/systemd/aureon-deploy.service` and `docs/deploy-automation.md` say dev02. Production
already runs the installed copy via the drop-in
`/etc/systemd/system/aureon-deploy.service.d/zz-production-frontend.conf`
(`ExecStart=/usr/local/libexec/aureon/deploy-poll.sh`, `FRONTEND_DIR=…-dev02`,
`FRONTEND_BRANCH=dev02`), so nothing changes at runtime.

**Check.** `diff /opt/private-ai/aureon/scripts/ops/deploy-poll.sh /usr/local/libexec/aureon/deploy-poll.sh && echo same`
and `systemctl cat aureon-deploy.service | grep -E 'ExecStart|FRONTEND'`;
`tail -n 20 /mnt/spasta-data/logs/deploy.log`.
**Rollback.** `git revert` (repo only; the installed copy is not touched by this change).

## 5. Orchestrator worker (defined, not activated)

**What (VERIFIED).** `compose.yaml` service `orchestrator-worker` (container
`aureon-orchestrator`), profile `orchestrator`, same image as the API
(`aureon-agentic:${IMAGE_TAG:-dev}`), `python -m app.workers.orchestrator`, networks
`aureon` + `private-ai`, hardened (read-only, cap_drop ALL, no-new-privileges), no ports, no
volumes, no Docker socket, `restart: unless-stopped`, after migrate + healthy API, 512m / 1 CPU.
Healthcheck `python -m app.workers.healthcheck --max-age 300`; the worker now touches the
heartbeat file after each pass that reached the database (`app/workers/orchestrator.py`).

**Activate (PROPOSED, owner approval).** It executes queued `orch.tasks` steps (Freefall
calls need `FREEFALL_BASE_URL` + signing key, otherwise steps fail `not_configured`). Check what
is waiting first:

```bash
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select status, count(*) from orch.tasks group by 1"
# Postgres is only reachable on the server-local `spasta-db` network, which every DB service joins
# through the UNTRACKED compose.override.yaml. Add the worker there first, or it cannot reach the DB:
#   orchestrator-worker:   { networks: [aureon, private-ai, spasta-db] }
docker compose config --services | grep -x orchestrator-worker   # with the profile enabled
docker compose config | sed -n '/orchestrator-worker:/,/^  [a-z]/p' | grep -A4 'networks:'   # must list spasta-db
# edit .env (by hand, owner): COMPOSE_PROFILES=coding,imaging,dhan,music,research,orchestrator
docker compose up -d orchestrator-worker
```

**Health checks.**

```bash
docker inspect aureon-orchestrator --format '{{.State.Health.Status}}'    # healthy
docker logs --since 10m aureon-orchestrator 2>&1 | grep -E 'orch_worker_started|orch_pass_failed|orch_leases_recovered'
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select count(*) from orch.tasks where status='running' and locked_until < now()"   # 0
```

**Rollback.** `docker compose stop orchestrator-worker && docker compose rm -f orchestrator-worker`,
then remove `orchestrator` from `COMPOSE_PROFILES`. Leases it held expire and the next worker
(or none) takes them over; no schema change.

## 6. Coding worker: honest "no model"

**What (VERIFIED).** `app/workers/coding.py` keeps `ollama = None` (no credentials added) and
adds to the `coding` agent's heartbeat details `model_client: null`, `code_tasks: "disabled"`,
`disabled: <NO_MODEL reason>`, `configured_model`. Code tasks still fail with the NO_MODEL
reason (unchanged). PROPOSED follow-up (not done): refuse `POST /api/code/tasks` up front
with 409 and that reason while no model client exists.

**Check.** `select details->>'code_tasks', details->>'disabled' from agents.agents where id='coding';`
**Rollback.** `git revert`.

## 7. Research worker back in production (PROPOSED, owner approval)

**Verified state.** `research-worker` is in `compose.yaml` under profile `research` and is
correct as is (same image, hardened, no ports, no socket, healthcheck, after migrate + API);
prod `.env` `COMPOSE_PROFILES=coding,imaging,dhan,music` lacks `research`, so deploys never
recreate it: container `aureon-research` (created 2026-11-23) runs an old dangling image
(`812179b43712`) while `aureon-agentic:dev` is 01ee9ae.

```bash
# after section 1 is deployed (0040 applied, image rebuilt):
# edit .env (by hand, owner): add `research` to COMPOSE_PROFILES
docker compose up -d --force-recreate research-worker      # same image as the API
docker inspect aureon-research --format '{{.Image}} {{.State.Health.Status}}'
docker image inspect aureon-agentic:dev --format '{{.Id}}'   # must match the line above
docker exec private-ai-postgres-1 psql -U aureon_app -d spasta -Atc \
  "select id, state, now()-last_heartbeat_at from agents.agents where kind='trading' order by id"
```

Rolling forward the old container also requires 0040: the new code reads the lease columns.

**Rollback.** Remove `research` from `COMPOSE_PROFILES`, then
`docker compose stop research-worker` (it releases held backtests on SIGTERM). To return to
the previous container image: `docker tag aureon-agentic:rollback aureon-agentic:dev &&
docker compose up -d --force-recreate research-worker`.

## Tests run for this branch

See the commit message / PR for exact totals: `ruff check .`, `ruff format --check .`,
`mypy app`, `pytest -q -m "not db"` and the `db` suite (incl. `tests/test_backtest_leases_db.py`,
`tests/test_research_db.py`, `tests/test_migrations_rollback.py` 0010→head round trip) on a
throwaway Postgres 17 + Redis.
