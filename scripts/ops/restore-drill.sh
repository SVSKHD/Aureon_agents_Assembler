#!/usr/bin/env bash
# Restore drill (docs/16-production-hardening.md, "Restore drill"): proves a backup restores.
#
#   scripts/ops/restore-drill.sh            # the latest backup
#   scripts/ops/restore-drill.sh aureon-20261102T013000Z
#
# DRILL_MODE=isolated (default) never touches the production Postgres server:
# 1. starts a throwaway Postgres container (same image as production, --network none,
#    memory/CPU limits, reads from the backup disk capped at DRILL_READ_MBPS, data in an
#    anonymous volume removed with the container);
# 2. verifies SHA256SUMS inside it (so the checksum read is throttled too);
# 3. creates the roles the manifest names (NOLOGIN), the recorded extensions and the public
#    helper functions, then pg_restore WITH owners and privileges; any restore error fails;
# 4. compares the alembic revision (and that this checkout knows it), the exact row count of
#    every table (missing and extra tables fail), and the catalog fingerprint (constraints,
#    indexes, triggers, functions, policies, owners, privileges, roles) with the manifest;
# 5. writes a JSON report to BACKUP_DIR/drills/ and removes ONLY the container it started.
# DRILL_MODE=server is the old drill: a scratch spasta_drill_<ts> database on the production
# server (restore.sh, no owners/privileges), alembic current via the migrate container, row
# counts; it drops only the scratch database it created.
# Exit 0 = drill passed.
set -euo pipefail
umask 077

# shellcheck source=scripts/ops/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

DRILL_MODE="${DRILL_MODE:-isolated}"
case "$DRILL_MODE" in
  isolated | server) ;;
  *) die "DRILL_MODE must be isolated or server" 2 ;;
esac
SRC="${1:-latest}"
[[ $# -le 1 ]] || die "usage: restore-drill.sh [backup]" 2
require_cmd docker python3 realpath

STAMP="$(date -u +%Y%m%d_%H%M%S)"
if [[ "$DRILL_MODE" == isolated ]]; then
  exec "$OPS_DIR/restore-drill-isolated.sh" "$SRC"
fi
DRILL_DB="spasta_drill_$STAMP"
valid_db_name "$DRILL_DB" || die "invalid drill database name" 2
[[ "$DRILL_DB" != "$PG_DB" ]] || die "drill database must differ from the live one" 2
CREATED=0
WORK="$(mktemp -d)"

drop_scratch() {
  local rc=$?
  # Only the database this run created, and only a spasta_drill_* name.
  if [[ "$CREATED" == 1 && "$DRILL_DB" == spasta_drill_* && "$DRILL_DB" != "$PG_DB" ]]; then
    log "dropping scratch database $DRILL_DB"
    psql_q postgres -c "DROP DATABASE IF EXISTS \"$DRILL_DB\"" ||
      log "WARNING: could not drop $DRILL_DB; drop it by hand"
  fi
  rm -rf -- "$WORK"
  exit "$rc"
}
trap drop_scratch EXIT

exists="$(psql_q postgres -c "SELECT 1 FROM pg_database WHERE datname = '$DRILL_DB'")"
[[ -z "$exists" ]] || die "$DRILL_DB already exists; not touching it" 3

SRC="$(resolve_backup "$SRC")"
[[ -f "$SRC/MANIFEST.json" ]] || die "not a backup: $SRC" 3

CREATED=1 # from here on the scratch DB may exist and is ours to drop
"$OPS_DIR/restore.sh" "$SRC" --target-db "$DRILL_DB" >"$WORK/restore.out"

# restore.sh restores with --no-owner --no-privileges, so the scratch copy belongs to PG_USER.
# The migrate image connects as the migrator role (MIGRATIONS_DATABASE_URL) when the scoped
# roles are in use, so let it read the version table of THIS scratch database only.
if [[ -n "${AUREON_MIGRATOR_ROLE:-}" ]]; then
  [[ "$AUREON_MIGRATOR_ROLE" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || die "invalid AUREON_MIGRATOR_ROLE" 2
  psql_q "$DRILL_DB" -c \
    "GRANT SELECT ON public.aureon_alembic_version TO \"$AUREON_MIGRATOR_ROLE\"" ||
    log "could not grant the version table to $AUREON_MIGRATOR_ROLE"
fi

log "alembic current on $DRILL_DB"
docker compose --project-directory "$AUREON_DIR" run --rm --no-deps -T migrate \
  python -m app.workers.migrate --current-for "$DRILL_DB" >"$WORK/alembic.out" 2>&1 ||
  log "alembic current failed (see report)"

log "row counts on $DRILL_DB"
row_count_sql | psql_q "$DRILL_DB" -f - >"$WORK/counts.txt"

mkdir -p "$BACKUP_DIR/drills"
REPORT="$BACKUP_DIR/drills/drill-$STAMP.json"
python3 - "$SRC/MANIFEST.json" "$WORK" "$DRILL_DB" "$REPORT" <<'PY'
import json, re, sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text())
work, db, report = Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
alembic_out = (work / "alembic.out").read_text()
revs = re.findall(r"^([0-9a-f]{4,32})\b", alembic_out, re.M)
restored = {}
for line in (work / "counts.txt").read_text().splitlines():
    if "|" in line:
        name, n = line.rsplit("|", 1)
        restored[name] = int(n)
expected = manifest.get("row_counts", {})
mismatches = {
    t: {"expected": n, "restored": restored.get(t)}
    for t, n in expected.items()
    if restored.get(t) != n
}
want_rev = manifest.get("alembic_revision")
result = {
    "backup": manifest.get("created_at"),
    "scratch_database": db,
    "alembic_current": revs[0] if revs else None,
    "alembic_expected": want_rev,
    "tables_checked": len(expected),
    "rows_expected": sum(expected.values()),
    "rows_restored": sum(v for k, v in restored.items() if k in expected),
    "mismatches": mismatches,
}
result["passed"] = bool(revs) and revs[0] == want_rev and not mismatches and bool(expected)
report.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
print(json.dumps(result, indent=2, sort_keys=True))
sys.exit(0 if result["passed"] else 1)
PY
log "drill passed; report $REPORT"
