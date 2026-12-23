#!/usr/bin/env bash
# Reproducible test baseline (docs/ops/test-baseline.md, TD-08).
#
# Runs the unit and/or DB suites of THIS checkout inside a runner image built from
# scripts/ops/test-baseline.Dockerfile, against a throwaway Postgres 17 + Redis 7.4 on a
# private, internal Docker network (no route to the internet, no published port). Nothing
# here touches the production database, Redis, containers or .env. Everything it starts is
# removed on exit.
#
#   scripts/ops/test-baseline.sh            # unit, then db
#   scripts/ops/test-baseline.sh unit       # pytest -m "not db"
#   scripts/ops/test-baseline.sh db -k mt5  # pytest -m db, extra pytest args after the suite
#
# Env: BASELINE_PG_IMAGE (postgres:17), BASELINE_REDIS_IMAGE (redis:7.4-alpine),
#      BASELINE_IMAGE (aureon-test-baseline:local), BASELINE_NO_BUILD=1 to reuse the image.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SUITE="${1:-all}"
[[ $# -gt 0 ]] && shift
case "$SUITE" in unit | db | all) ;; *)
  echo "usage: $0 [unit|db|all] [pytest args...]" >&2
  exit 2
  ;;
esac

PG_IMAGE="${BASELINE_PG_IMAGE:-postgres:17}"
REDIS_IMAGE="${BASELINE_REDIS_IMAGE:-redis:7.4-alpine}"
IMAGE="${BASELINE_IMAGE:-aureon-test-baseline:local}"
ID="aureon-baseline-$$"
NET="$ID-net"
PG="$ID-pg"
REDIS="$ID-redis"
RUNNER="$ID-runner"
# Throwaway credentials for a throwaway container, as in .github/workflows/nightly.yml.
DB_URL="postgresql+asyncpg://aureon:aureon-ci-only@$PG:5432/aureon_test"

log() { printf '%s test-baseline %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }

# shellcheck disable=SC2317,SC2329 # called by the EXIT trap
cleanup() {
  # the runner too: a stopped script (SIGTERM) must not leave a pytest container running
  docker rm -f "$RUNNER" "$PG" "$REDIS" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 143' TERM INT

if [[ "${BASELINE_NO_BUILD:-0}" != 1 ]]; then
  log "building $IMAGE"
  docker build -q -f "$ROOT/scripts/ops/test-baseline.Dockerfile" -t "$IMAGE" "$ROOT" >/dev/null
fi

docker network create --internal "$NET" >/dev/null
docker run -d --rm --name "$PG" --network "$NET" -e POSTGRES_USER=aureon \
  -e POSTGRES_PASSWORD=aureon-ci-only -e POSTGRES_DB=aureon_test "$PG_IMAGE" >/dev/null
docker run -d --rm --name "$REDIS" --network "$NET" "$REDIS_IMAGE" >/dev/null
for _ in $(seq 60); do
  docker exec "$PG" pg_isready -q -U aureon -d aureon_test 2>/dev/null && break
  sleep 1
done
docker exec "$PG" pg_isready -q -U aureon -d aureon_test || {
  log "postgres did not come up"
  exit 1
}

run() { # $1 = marker expression, rest = pytest args (the DB env is set by the caller)
  local marker="$1"
  shift
  log "pytest -m '$marker' $*"
  docker run --rm --name "$RUNNER" --network "$NET" --user "$(id -u):$(id -g)" \
    -v "$ROOT:/src:ro" --tmpfs /tmp:exec "${db_env[@]}" \
    "$IMAGE" python -m pytest -q -p no:cacheprovider -m "$marker" "$@"
}

rc=0
# Unit tests run as the per-PR CI runs them: no TEST_DATABASE_URL, Redis unreachable (several
# assert exactly that). Only the db suite gets the throwaway services.
db_env=()
if [[ "$SUITE" == unit || "$SUITE" == all ]]; then run "not db" "$@" || rc=$?; fi
db_env=(-e "TEST_DATABASE_URL=$DB_URL" -e "TEST_REDIS_URL=redis://$REDIS:6379/15")
if [[ "$SUITE" == db || "$SUITE" == all ]]; then
  log "db suite against $PG_IMAGE + $REDIS_IMAGE"
  run "db" "$@" || rc=$?
fi
exit "$rc"
