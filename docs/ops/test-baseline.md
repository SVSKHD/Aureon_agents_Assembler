# Reproducible test baseline (TD-08) and the deploy CI gate (TD-07)

Branch `fix/phase2-test-baseline` (from `fix/phase1-stabilization` @ `b580a0e`). Local only:
nothing here is deployed, installed or pushed.

## 1. The baseline command

```bash
scripts/ops/test-baseline.sh          # unit suite, then db suite (~10 + ~26 min)
scripts/ops/test-baseline.sh unit     # pytest -m "not db"
scripts/ops/test-baseline.sh db       # pytest -m db
scripts/ops/test-baseline.sh db tests/test_mt5_records_db.py -x   # extra pytest args
BASELINE_NO_BUILD=1 scripts/ops/test-baseline.sh unit             # reuse the built image
```

What it does (`scripts/ops/test-baseline.sh`, image `scripts/ops/test-baseline.Dockerfile`):

- Builds `aureon-test-baseline:local`: `python:3.12-slim` (Debian 13) + the project's
  dependencies (`pip install -c constraints.txt ".[dev]"`, then the package itself is uninstalled) + the tools
  the suites need and a host may lack: `ffmpeg`/`ffprobe`, `postgresql-client` **17** (same
  major as the production Postgres container, `postgres:17`), `git`, `openssl`, `shellcheck`,
  `util-linux` (`flock`, `setpriv`).
- Creates a private `docker network create --internal` network (no route out, no published
  port) with a throwaway `postgres:17` and `redis:7.4-alpine`; removes all of it on exit.
- Mounts the checkout **read-only** at `/src` and runs pytest as the calling UID
  (`PYTHONPATH=/src`, so the code under test is the checkout, never an installed copy).
- Unit suite: run as per-PR CI runs it, without `TEST_DATABASE_URL` and with Redis
  unreachable (several unit tests assert exactly that). DB suite: `TEST_DATABASE_URL` /
  `TEST_REDIS_URL` point at the throwaway services.

Nothing touches the production database, Redis, containers or `.env`.

Overrides: `BASELINE_PG_IMAGE` (default `postgres:17`; CI nightly uses 16 with a 16 client),
`BASELINE_REDIS_IMAGE`, `BASELINE_IMAGE`, `BASELINE_NO_BUILD=1`.

## 2. Baseline totals

| Run | Command | Result |
|---|---|---|
| **Unit, container** (code as committed on this branch; only this doc changed after the run) | `scripts/ops/test-baseline.sh unit` | **1909 passed, 6 skipped, 0 failed** (10m57s) |
| **DB, container** (same run) | `scripts/ops/test-baseline.sh db` | **583 passed, 0 skipped, 0 failed** (32m38s) |
| Unit, host venv, TEST_* vars set to live services | `pytest -m "not db"` | 1848 passed, 67 skipped, 0 failed (skips: no ffmpeg/shellcheck/docker etc. on host) |
| DB, host, the 5 affected files only | `pytest tests/test_music_*_db.py tests/test_market_db.py tests/test_mt5_records_db.py tests/test_ops_scripts.py` | 72 passed, 18 skipped (ffmpeg / pg_dump 16 < server 17 / shellcheck), 0 failed |
| Unit, host venv (before, `b580a0e`) | `pytest -m "not db"` | 1834 passed, 72 skipped, 0 failed |
| DB, host (before, `b580a0e`) | `pytest -m db` + `postgres:17` | 555 passed, 7 skipped, **18 failed, 1 error** |

Unit count rose by 9 (the CI-gate tests of §4). The 6 unit skips in the container are by
design: `tests/test_trading_stream.py` (2, need `TEST_DATABASE_URL`), `tests/test_ratelimit.py`
(3, need Redis), `tests/test_compose_hardening.py` (1, needs the docker CLI).

The canonical baseline is the container run: every test executes there. A bare host gives
explicit skips, never failures, for missing tools.

## 3. The 19 formerly failing DB tests

| Test(s) | Class | Root cause | Resolution |
|---|---|---|---|
| `tests/test_music_library_db.py` (15 tests) | (a) environment + missing guard | `_wav()` shells out to `ffmpeg` to make a tone; this host has no FFmpeg (`FileNotFoundError: 'ffmpeg'`). Every other music test file already skips without ffmpeg; this one did not. | Runner image has FFmpeg 7.1 (all 15 pass there). Added the same `shutil.which("ffmpeg")` skip the other music tests use, so a bare host reports a skip, not a failure. |
| `tests/test_music_api_db.py::test_upload_duplicate_preview_and_isolation` (setup error) | (a) environment + hard-coded path | The module fixture `mp3` ran `/usr/bin/ffmpeg` (absolute path). | Runner image; fixture now runs `ffmpeg` from PATH and skips when absent. |
| `tests/test_ops_scripts.py::test_real_backup_and_restore_drill` | (a) environment | Host `pg_dump` is 16.16, the test server is 17: `pg_dump: error: aborting because of server version mismatch`. In production pg_dump runs *inside* the Postgres container (`scripts/ops/lib.sh` `pg_exec`), so client = server there; CI nightly pairs a 16 server with a 16 client. | Runner image ships the 17 client (passes). The test now skips with an explicit reason when the host client is older than the server, instead of failing. |
| `tests/test_market_db.py::test_screener_inline_run_matches_real_candles` | (b) test bug, wall-clock dependent | The fixture wrote 67 × 15m bars (16h45m) ending at the last closed bar. `change_pct` is defined against the previous IST day's close *in the loaded window* (documented in `app/agents/research/screener.py`); after ~16:30 IST the window no longer reaches the previous day, so `change_pct` is `None` by design and the assertion fails. Also explains the nightly CI (20:00 IST) db-test failures. | Test only: `cross_up_close(n_down=110)` (≈30h of bars) plus an assertion that the window exceeds 25h. App unchanged. |
| `tests/test_mt5_records_db.py::test_retention_purge_only_when_configured` | (b) test bug, date dependent (time bomb) | The "recent" row used `row()`'s fixed default `utc_time` 2026-11-13. From 2026-12-13 it is older than the 30-day retention, so the purge deletes 2 rows instead of 1. `purge()` is correct. | Test only: the kept row is dated `now`. |

Also (reported by the Phase 2 coordinator, reproduced on `b580a0e`):

| Test | Class | Root cause | Resolution |
|---|---|---|---|
| `tests/test_health.py::test_readiness_reports_each_failure` (unit) | (b) test bug, environment dependent | Expected 503 relying on the `settings` fixture's closed default ports; with `TEST_DATABASE_URL`/`TEST_REDIS_URL` set to live services (e.g. one shell exporting them for both suites) readiness is 200. | Test now builds its own app with Postgres and Redis on closed ports; passes with and without the `TEST_*` vars. Rule anyway: run the unit suite as CI does, without `TEST_*` vars (`test-baseline.sh unit` does). |

No (c) application bug was found. No application code changed.

## 4. TD-07: deploy CI gate (prepared, NOT installed)

`scripts/ops/deploy-poll.sh` now holds a backend commit until GitHub reports CI passed for
that exact SHA. The installed copy `/usr/local/libexec/aureon/deploy-poll.sh` is unchanged.

Behaviour (`ci_gate` / `ci_verdict` in the script):

- Only for targets in `CI_GATE_TARGETS` (default `backend`; the frontend has no CI here).
- Asks `GET /repos/SVSKHD/Aureon_agents_Assembler/commits/<sha>/check-runs` and
  `.../commits/<sha>/status`, unauthenticated, `curl -f --max-time 20`.
- Passes only when every check run (latest per name, so a re-run counts) completed as
  success/neutral/skipped, every name in `CI_GATE_REQUIRED_CHECKS` (default `test`, the
  `ci.yml` job that runs on each push to `main`) exists, and the combined status is success
  when it has any context (no contexts reads `pending`/0 on GitHub and is ignored).
- **Fails closed**: failed, cancelled, running, missing checks, HTTP error (unreachable,
  rate-limited 403, unknown commit 422) or unreadable JSON → no deploy. One log line, e.g.
  `backend: CI gate BLOCKED 3e4aea87a500: failure check runs test=failure; not deploying
  (next check in 300s; override: /mnt/spasta-data/logs/DEPLOY_SKIP_CI_GATE)`.
- Rate limit: the API is asked only for a not-yet-deployed head SHA; the verdict is cached
  in `$LOG_DIR/.ci-gate-<target>` (`sha verdict epoch detail`); a non-green SHA is re-asked at
  most every `CI_GATE_RECHECK_SECONDS` (300) → at most 24 requests/hour; a pass is never
  re-asked. A held deploy is not a poller failure (exit 0).
- Override: `touch /mnt/spasta-data/logs/DEPLOY_SKIP_CI_GATE` (empty file = skip the gate for
  every commit) or write SHAs into it one per line (only those). Each use is logged
  `CI gate SKIPPED for <sha> by …`. Remove the file afterwards.

Tests (no network; fake `curl` on PATH answering from files):
`tests/test_v161_deploy_scripts.py::test_ci_gate_*` (9 tests: green deploys and is cached;
red blocked + cached + a passing re-run picked up; running/missing checks wait; failed or
pending combined status; offline/HTTP-error/garbage fail closed; per-SHA and empty override;
target scoping; wiring before any deploy). The three existing `_poll` tests now get a green
fake GitHub by default.

### Install (owner, when ready)

```bash
# after the change is merged to main and /opt/private-ai/aureon is at that commit
sudo install -m 0755 /opt/private-ai/aureon/scripts/ops/deploy-poll.sh /usr/local/libexec/aureon/deploy-poll.sh
diff /opt/private-ai/aureon/scripts/ops/deploy-poll.sh /usr/local/libexec/aureon/deploy-poll.sh && echo same
tail -f /mnt/spasta-data/logs/deploy.log     # next new main commit: "CI gate passed" / "BLOCKED"
```

Caveat: the commit that *installs* the gate is itself deployed by the old poller.

### Rollback

`sudo install -m 0755 <previous copy> /usr/local/libexec/aureon/deploy-poll.sh` (keep a copy
before installing, e.g. `/usr/local/libexec/aureon/deploy-poll.sh.pre-gate`), or immediately:
`touch /mnt/spasta-data/logs/DEPLOY_SKIP_CI_GATE`. `rm /mnt/spasta-data/logs/.ci-gate-*` clears
the cache.

### GitHub settings the owner should enable (cannot be done from here)

Branch protection / ruleset on `main` of `SVSKHD/Aureon_agents_Assembler`:
1. Require a pull request before merging (no direct pushes).
2. Require status checks to pass: `test` (workflow CI); require branches to be up to date.
3. Do not allow bypassing the above (include administrators).
4. Block force pushes and branch deletion.
Optional: the same for `dev02` of `SVSKHD/ASTRA-FRONTEND` once it has CI; consider making the
nightly `db-test` a required check for releases. Protection stops red PRs merging; the poller
gate stops a red `main` push (e.g. a semantic merge conflict) from deploying.
