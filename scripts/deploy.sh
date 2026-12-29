#!/usr/bin/env bash
# Backend deploy (docs/deploy-automation.md): bring the server to origin/main.
#
#   scripts/deploy.sh            # deploy if origin/main moved since the last good deploy
#   scripts/deploy.sh --force    # rebuild and redeploy even if nothing moved
#
# fetch -> reset to origin/main -> docker compose build -> migrate -> verify the schema is at
# head (`migrate --check`, read-only) -> up -d -> wait up to 60 s for /api/health/ready to pass
# READY_PASSES (2) checks in a row. A pass is HTTP 200 AND a JSON body with status "ready" and
# every check ok: a 2xx alone (a proxy page, a half-started app) never promotes a release.
# On any failure the previous image and commit come back (`aureon-agentic:rollback` -> `:dev`,
# git reset to the old SHA, up -d) and the last-good marker is left untouched.
# Database-aware (Phase 5, B-13): the database revision is recorded before `migrate`. If the
# release fails after migrations ran, the old image cannot start on the newer schema (its
# `migrate` service refuses an unknown revision), so the database goes back first, and only
# when every migration crossed declares ROLLBACK_SAFETY = "keep_data" (a tested downgrade that
# keeps all rows; app/workers/migrate.py --rollback-plan). Anything else is irreversible or
# uncertain: nothing is downgraded, re-tagged or reset, the deploy stops with exit 4 and the
# owner decides. A destructive downgrade is never run automatically.
# Exit: 0 deployed | 1 failed, rolled back healthy | 2 failed AND the rollback is unhealthy |
# 3 failed before anything changed (fetch / validation): the running release is untouched |
# 4 failed after migrations that cannot be undone automatically: rollback BLOCKED, the failed
#   release is left as it is for the owner (the poller records it; no retry of that SHA).
# Stages (docs/33-deploy-progress.md): pulling, validating, building, migrating, restarting,
# health_checking, verifying (the running api image carries the expected commit), and
# rolling_back when a release had to be put back.
# Prebuilt images: when `<image>:rel-<12 characters of the commit>` exists for every image this
# server builds and carries that commit as its revision, they are used and nothing is built (a build
# writes hundreds of MB, which can starve other services on the same disk). With the file
# $DEPLOY_LOG_DIR/DEPLOY_PREBUILT_ONLY present a commit without them is refused (exit 3).
# Phase timestamps (build, migrate, deploy, health_ok, rollback) and a one-line failure reason
# go to $DEPLOY_LOG_DIR/.deploy-backend.phases; deploy-poll.sh hands them to the deploy record
# (docs/32-devops-monitoring.md). The built images carry the commit as their OCI revision.
# Lock-protected (flock): a second deploy waits for the first. Server-local files (.env,
# .env.migrate, compose.override.yaml, scripts/ops/ops.env) are untracked and never touched;
# local edits to tracked files are stashed (named), never lost. Never touches Postgres data
# (except a keep_data downgrade, above) or TRADING_LIVE_ENABLED.
set -euo pipefail
umask 027

main() {
  local repo branch log_dir log_file lock state force=0
  phases="" # global: phase() and stage() append to it
  check_error=""
  last_ready=""
  pre_applied="" # global: the database revision(s) before migrate, comma-separated
  migrate_started=0
  db_block=""
  repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
  branch="${DEPLOY_BRANCH:-main}"
  log_dir="${DEPLOY_LOG_DIR:-/mnt/spasta-data/logs}"
  log_file="$log_dir/deploy.log"
  lock="$log_dir/.deploy-backend.lock"
  state="$log_dir/.deployed-backend"
  phases="$log_dir/.deploy-backend.phases"
  [[ "${1:-}" == "--force" ]] && force=1

  mkdir -p "$log_dir"
  exec 9>"$lock"
  flock 9
  # Timestamped into deploy.log and, unchanged, to stdout (the journal when run by systemd).
  exec > >(while IFS= read -r l; do
    printf '%s backend %s\n' "$(date -u +%FT%TZ)" "$l" >>"$log_file"
    printf '%s\n' "$l"
  done) 2>&1

  cd "$repo"
  # Stages and phase timestamps for the deploy record (deploy-poll.sh reports them live to
  # app.workers.deploy_progress and passes them to deploy_record at the end); a release is
  # recorded as verified only when `health_ok` is written below.
  : >"$phases"
  stage pulling running
  local cur want
  if ! git fetch --quiet origin "$branch"; then
    stage pulling failed "git fetch origin/$branch failed"
    phase failure "git fetch failed"
    return 3
  fi
  want="$(git rev-parse "origin/$branch")"
  cur="$(cat "$state" 2>/dev/null || git rev-parse HEAD)"
  if [[ "$force" == 0 && "$cur" == "$want" && -f "$state" ]]; then
    stage pulling succeeded "already at ${want:0:12}"
    echo "up to date at ${want:0:12}"
    return 0
  fi
  echo "deploy ${cur:0:12} -> ${want:0:12} (force=$force)"
  phase sha "$want"
  # The PR a GitHub merge commit came from ("Merge pull request #46 from ...").
  local pr
  pr="$(git log -1 --format=%s "$want" | sed -nE 's/^Merge pull request #([0-9]+) .*/\1/p')"
  [[ -n "$pr" ]] && phase pr "$pr"

  [[ "$(git rev-parse --abbrev-ref HEAD)" == "$branch" ]] || git checkout --quiet "$branch"
  if ! git diff --quiet || ! git diff --cached --quiet; then
    git stash push --quiet -m "deploy.sh $(date -u +%FT%TZ): local edits before ${want:0:12}"
    echo "WARN: stashed local edits to tracked files (git stash list)"
  fi

  # Keep the running images for rollback (each one that exists). Profile workers (coding,
  # imaging) are built and updated too when .env sets COMPOSE_PROFILES (docs/deploy-automation.md).
  local img
  for img in aureon-agentic aureon-coding aureon-imaging aureon-music; do
    if docker image inspect "$img:dev" >/dev/null 2>&1; then
      docker tag "$img:dev" "$img:rollback"
    fi
  done

  git reset --quiet --hard "$want"
  stage pulling succeeded "${want:0:12}"
  export AUREON_GIT_SHA="$want" # the images' OCI revision label

  # Nothing has changed on the running stack yet: a failure here leaves it as it is (exit 3).
  stage validating running
  if ! validate_checkout "$want"; then
    stage validating failed "$check_error"
    phase failure "validation: $check_error"
    echo "FAILED ${want:0:12}: $check_error (nothing deployed)"
    git reset --quiet --hard "$cur"
    return 3
  fi
  stage validating succeeded

  local fail=""
  if run_stages "$want"; then
    phase health_ok
    echo "$want" >"$state"
    write_production_status "$want" "$cur"
    echo "OK ${want:0:12} healthy and verified"
    return 0
  fi

  phase failure "$fail"
  echo "FAILED ${want:0:12} ($fail): rolling back to ${cur:0:12}"
  stage rolling_back running "to ${cur:0:12}"
  phase rollback_started
  # The database first, with the NEW image (it has the downgrade scripts), before anything
  # else changes: if it cannot go back safely, nothing else moves either.
  if ((migrate_started)) && ! database_rollback; then
    stage rolling_back failed "BLOCKED: $db_block"
    phase rollback_blocked "$db_block"
    echo "ROLLBACK BLOCKED at ${want:0:12} ($fail): $db_block."
    echo "Nothing was downgraded, re-tagged or reset: the failed release is still in place and"
    echo "the owner decides (docs/platform/PHASE_5_DEPLOYMENT_ROLLBACK.md)."
    return 4
  fi
  git reset --quiet --hard "$cur"
  for img in aureon-agentic aureon-coding aureon-imaging aureon-music; do
    if docker image inspect "$img:rollback" >/dev/null 2>&1; then
      docker tag "$img:rollback" "$img:dev"
    fi
  done
  if docker compose up -d && wait_ready "${DEPLOY_ROLLBACK_READY_SECONDS:-90}"; then
    phase rollback_finished
    stage rolling_back succeeded "${cur:0:12} is healthy again"
    echo "ROLLED BACK to ${cur:0:12} (healthy)"
    return 1
  fi
  phase rollback_finished
  stage rolling_back failed "the previous release is not healthy either ($last_ready)"
  echo "ROLLBACK UNHEALTHY at ${cur:0:12}: needs a human (scripts/ops/healthcheck.sh)"
  return 2
}

# The stages that change the running stack; sets $fail (and marks the stage failed) on the
# first failure. $1 = the commit being deployed.
run_stages() {
  local want="$1"
  stage building running
  phase build_started
  if prebuilt_images "$want"; then
    local img
    for img in "${prebuilt[@]}"; do
      docker tag "$img:rel-${want:0:12}" "$img:dev"
    done
    echo "images: prebuilt for ${want:0:12} (${prebuilt[*]})"
  elif ! docker compose build --quiet; then
    failed building "docker compose build failed"
    return 1
  fi
  phase build_finished
  stage building succeeded
  stage migrating running
  record_db_revision
  migrate_started=1
  if ! docker compose run --rm migrate; then
    failed migrating "migrate failed"
    return 1
  fi
  phase migrate_finished
  if ! migrations_at_head; then
    failed migrating "migrations not at head after migrate"
    return 1
  fi
  stage migrating succeeded
  stage restarting running
  phase deploy_started
  if ! docker compose up -d; then
    failed restarting "docker compose up failed"
    return 1
  fi
  phase deploy_finished
  stage restarting succeeded
  stage health_checking running
  if ! wait_ready "${DEPLOY_READY_SECONDS:-60}"; then
    failed health_checking "readiness: $last_ready"
    return 1
  fi
  stage health_checking succeeded
  stage verifying running
  if ! verify_release "$want"; then
    failed verifying "$check_error"
    return 1
  fi
  stage verifying succeeded "running ${want:0:12}"
  return 0
}

failed() { # STAGE REASON
  stage "$1" failed "$2"
  fail="$2"
}

# Before anything changes: the checkout is the commit to deploy and the compose file is valid.
validate_checkout() { # $1 = want; sets $check_error
  local head
  head="$(git rev-parse HEAD)"
  if [[ "$head" != "$1" ]]; then
    check_error="checkout is ${head:0:12}, expected ${1:0:12}"
    return 1
  fi
  if ! docker compose config --quiet >/dev/null 2>&1; then
    check_error="docker compose config is invalid"
    return 1
  fi
  if [[ -e "${DEPLOY_LOG_DIR:-/mnt/spasta-data/logs}/DEPLOY_PREBUILT_ONLY" ]] && ! prebuilt_images "$1"; then
    check_error="no prebuilt images for ${1:0:12} and DEPLOY_PREBUILT_ONLY is set"
    return 1
  fi
  # One valid migration chain with a single head (docs/ops/migration-coordination.md): two PRs
  # merged with the same revision or parent must never reach `alembic upgrade`.
  if [[ -f scripts/ci/check_migrations.py ]]; then
    local out
    if ! out="$(python3 scripts/ci/check_migrations.py --quiet 2>&1)"; then
      check_error="migrations: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-280)"
      return 1
    fi
  fi
}

# The last `name=value` this deploy wrote for $1 into the phases file.
phase_value() {
  sed -n "s/^$1=//p" "$phases" 2>/dev/null | tail -n 1
}

# For other sessions (docs/ops/migration-coordination.md): what production runs now. Best
# effort, never fails a deploy. No secrets: commit, PR, migration head, times.
write_production_status() { # $1 = want, $2 = previous
  local dir="${OPS_STATUS_DIR:-/mnt/spasta-data/ops-status}" head="" pr tmp
  mkdir -p "$dir" 2>/dev/null || return 0
  if [[ -f scripts/ci/check_migrations.py ]]; then
    head="$(python3 scripts/ci/check_migrations.py --print-head 2>/dev/null || true)"
  fi
  pr="$(phase_value pr)"
  tmp="$dir/.production-backend.json.$$"
  python3 -c '
import json, sys
from datetime import datetime, timezone
want, prev, head, pr, out = sys.argv[1:6]
doc = {"format": 1, "target": "backend", "sha": want, "previous_sha": prev,
       "pr": int(pr) if pr.isdigit() else None, "migration_head": head or None,
       "deployed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
open(out, "w").write(json.dumps(doc, indent=2, sort_keys=True) + "\n")
' "$1" "$2" "$head" "$pr" "$tmp" 2>/dev/null || { rm -f "$tmp"; return 0; }
  chmod 644 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$dir/production-backend.json" 2>/dev/null || { rm -f "$tmp"; return 0; }
  printf '%s backend %s pr=%s migration_head=%s\n' "$(date -u +%FT%TZ)" "$1" "${pr:-none}" \
    "${head:-unknown}" >>"$dir/production-changes.log" 2>/dev/null || true
}

# True when every image this server builds exists as `<image>:rel-<commit>` with that commit as its
# revision label; sets $prebuilt to their names. Read-only.
prebuilt_images() { # $1 = want
  local img rev
  prebuilt=()
  while IFS= read -r img; do
    rev="$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
      "$img:rel-${1:0:12}" 2>/dev/null || true)"
    [[ "$rev" == "$1" ]] || return 1
    prebuilt+=("$img")
  done < <(docker compose config --images 2>/dev/null | sed -nE 's/^(aureon-[a-z-]+):dev$/\1/p' | sort -u)
  ((${#prebuilt[@]} > 0))
}

# After the health check: the release that answers is the expected commit. The running API
# container's image must carry it as its OCI revision label (built with GIT_SHA=$want).
verify_release() { # $1 = want; sets $check_error
  local head cid rev
  head="$(git rev-parse HEAD)"
  if [[ "$head" != "$1" ]]; then
    check_error="checkout moved to ${head:0:12} during the deploy"
    return 1
  fi
  cid="$(docker compose ps --quiet api 2>/dev/null | head -n 1)"
  if [[ -z "$cid" ]]; then
    check_error="no running api container"
    return 1
  fi
  rev="$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
    "$cid" 2>/dev/null || true)"
  if [[ "$rev" != "$1" ]]; then
    check_error="the running api image is ${rev:0:12}, expected ${1:0:12}"
    [[ -n "$rev" ]] || check_error="the running api image has no revision label"
    return 1
  fi
}

# stage NAME STATUS [DETAIL]: one `stage=name|status|time|detail` line (docs/33).
stage() {
  local detail
  detail="$(printf '%s' "${3:-}" | tr -d '\n\r|' | cut -c1-300)"
  printf 'stage=%s|%s|%s|%s\n' "$1" "$2" "$(date -u +%FT%TZ)" "$detail" >>"$phases"
}

# phase NAME [VALUE]: one `name=value` line (default value: now, UTC) in the phases file.
phase() {
  printf '%s=%s\n' "$1" "$(printf '%s' "${2:-$(date -u +%FT%TZ)}" | tr -d '\n\r' | cut -c1-300)" \
    >>"$phases"
}

# Read-only: the database's recorded revision must be the image's head. `migrate` already
# verifies this after upgrading; checked again here so a deploy never proceeds on a pending
# (exit 3) or diverged (exit 4) schema even if the migrate service is overridden locally.
migrations_at_head() {
  local out rc=0
  out="$(docker compose run --rm --no-deps -T migrate python -m app.workers.migrate --check 2>&1)" \
    || rc=$?
  printf '%s\n' "$out" | grep -A1 -F '=== aureon migration check ===' | tail -n 1 || true
  case "$rc" in
    0) echo "migrations: at head" ;;
    3) echo "migrations: PENDING after migrate (see the report above)" ;;
    4) echo "migrations: DIVERGED (the database records revisions this build lacks)" ;;
    *) echo "migrations: check failed (exit $rc)" ;;
  esac
  return "$rc"
}

# The database's applied revisions, comma-separated (read-only `migrate --check`; its exit
# code says pending/diverged, which is normal here). Fails when they cannot be read.
db_applied() {
  { docker compose run --rm --no-deps -T migrate python -m app.workers.migrate --check \
    2>/dev/null || true; } | grep -A1 -F '=== aureon migration check ===' | tail -n 1 | python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(1)
applied = doc.get("applied") if isinstance(doc, dict) else None
if doc.get("state") == "unreachable" or not isinstance(applied, list):
    sys.exit(1)
print(",".join(sorted(str(a) for a in applied)))'
}

record_db_revision() { # sets pre_applied ("" when unreadable: a later failure then blocks)
  pre_applied="$(db_applied)" || pre_applied=""
  phase db_revision_before "${pre_applied:-unknown}"
  echo "database revision before migrate: ${pre_applied:-unknown}"
}

# After a failed release whose migrate step ran: put the database back where it was, or
# refuse. 0 = the database is at pre_applied again (or never left it); 1 = blocked ($db_block).
database_rollback() {
  local now out rc=0 reason
  if [[ -z "$pre_applied" ]]; then
    db_block="the database revision before migrate was not recorded"
    return 1
  fi
  if ! now="$(db_applied)"; then
    db_block="the database revision cannot be read"
    return 1
  fi
  if [[ "$now" == "$pre_applied" ]]; then
    echo "database: still at ${now:-base}; rolling back the images is enough"
    return 0
  fi
  echo "database: ${pre_applied:-base} -> $now during this deploy"
  if [[ -z "$pre_applied" || "$pre_applied" == *,* ]]; then
    db_block="the database recorded '${pre_applied}' before the deploy (not one revision)"
    return 1
  fi
  out="$(docker compose run --rm --no-deps -T migrate python -m app.workers.migrate \
    --downgrade-to "$pre_applied" 2>&1)" || rc=$?
  reason="$(printf '%s\n' "$out" | grep -A1 -F '=== aureon rollback plan ===' | tail -n 1 |
    python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("reason") or "")
except Exception: print("")' 2>/dev/null || true)"
  if ((rc != 0)); then
    if ((rc == 5)); then
      db_block="no automatic downgrade from $now to $pre_applied: ${reason:-plan refused}"
    else
      db_block="the downgrade from $now to $pre_applied failed (exit $rc)"
    fi
    return 1
  fi
  if ! now="$(db_applied)" || [[ "$now" != "$pre_applied" ]]; then
    db_block="after the downgrade the database is at '${now:-unknown}', not $pre_applied"
    return 1
  fi
  phase db_downgraded "$pre_applied"
  echo "database: downgraded to $pre_applied (keep_data migrations only)"
}

# One readiness probe: HTTP 200 and {"status": "ready", "checks": {name: {"ok": true}, ...}}.
ready_once() {
  local body code
  body="$(mktemp)"
  code="$(curl -sS -o "$body" -w '%{http_code}' --max-time 4 "$READY_URL" 2>/dev/null)" || code=000
  if [[ "$code" != "200" ]]; then
    last_ready="HTTP ${code:-000}"
    rm -f "$body"
    return 1
  fi
  if last_ready="$(python3 - "$body" <<'PY'
import json, sys
try:
    doc = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("HTTP 200 but the body is not JSON"); sys.exit(1)
if not isinstance(doc, dict) or doc.get("status") != "ready":
    status = doc.get("status") if isinstance(doc, dict) else None
    print(f"HTTP 200 but status={status!r}"); sys.exit(1)
checks = doc.get("checks")
if not isinstance(checks, dict) or not checks:
    print("HTTP 200 but no checks in the body"); sys.exit(1)
bad = sorted(k for k, v in checks.items() if not (isinstance(v, dict) and v.get("ok") is True))
if bad:
    print("HTTP 200 but failing: " + ", ".join(bad)); sys.exit(1)
print("ready")
PY
  )"; then
    rm -f "$body"
    return 0
  fi
  rm -f "$body"
  return 1
}

wait_ready() { # $1 = seconds; needs READY_PASSES consecutive passing probes
  local deadline=$((SECONDS + $1)) passes=0 need="${READY_PASSES:-2}"
  last_ready="no answer"
  while ((SECONDS < deadline)); do
    if ready_once; then
      passes=$((passes + 1))
      ((passes >= need)) && return 0
    else
      passes=0
    fi
    sleep "${DEPLOY_READY_INTERVAL:-3}"
  done
  echo "health: $READY_URL not ready within $1 s (last: $last_ready)"
  return 1
}

READY_URL="${DEPLOY_READY_URL:-http://127.0.0.1:8000/api/health/ready}"
last_ready=""

# Whole file is parsed before main runs, so `git reset` replacing this file mid-deploy is safe.
main "$@"
exit $?
