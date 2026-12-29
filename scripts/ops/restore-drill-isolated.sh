#!/usr/bin/env bash
# Isolated restore drill: restore-drill.sh runs this when DRILL_MODE=isolated (the default).
# See restore-drill.sh for what it proves. It never connects to the production Postgres
# server; the only production object it reads is the image name of the Postgres container.
#
#   DRILL_PG_IMAGE      image to run (default: the production Postgres container's image)
#   DRILL_READ_MBPS     read cap on the backup disk, MB/s (default 40; 0 = no cap, only
#                       when the backup is not on the production data disk)
#   DRILL_READ_DEVICE   block device to cap (default: the whole disk under the backup)
#   DRILL_MEMORY        container memory limit (default 2g)
#   DRILL_CPUS          container CPU limit (default 1)
#   DRILL_READY_SECONDS how long to wait for the drill Postgres (default 120)
set -euo pipefail
umask 077

# shellcheck source=scripts/ops/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SRC="${1:-latest}"
[[ $# -le 1 ]] || die "usage: restore-drill-isolated.sh [backup]" 2
require_cmd docker python3 realpath

DRILL_READ_MBPS="${DRILL_READ_MBPS:-40}"
DRILL_MEMORY="${DRILL_MEMORY:-2g}"
DRILL_CPUS="${DRILL_CPUS:-1}"
DRILL_READY_SECONDS="${DRILL_READY_SECONDS:-120}"
[[ "$DRILL_READ_MBPS" =~ ^[0-9]+$ ]] || die "DRILL_READ_MBPS must be a whole number" 2
[[ "$DRILL_MEMORY" =~ ^[0-9]+[kmg]?$ ]] || die "DRILL_MEMORY must look like 2g" 2
[[ "$DRILL_CPUS" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "DRILL_CPUS must be a number" 2
[[ "$DRILL_READY_SECONDS" =~ ^[0-9]+$ ]] || die "DRILL_READY_SECONDS must be a whole number" 2

SRC="$(resolve_backup "$SRC")"
[[ -f "$SRC/MANIFEST.json" && -f "$SRC/SHA256SUMS" ]] || die "not a backup: $SRC" 3

STAMP="$(date -u +%Y%m%d_%H%M%S)"
NAME="aureon-drill-$STAMP"
DB="aureon_drill"
STARTED=0
WORK="$(mktemp -d)"

remove_container() {
  local rc=$?
  # Only the container this run started, and only an aureon-drill-* name.
  if [[ "$STARTED" == 1 && "$NAME" == aureon-drill-* ]]; then
    log "removing drill container $NAME"
    docker rm -f -v "$NAME" >/dev/null 2>&1 || log "WARNING: could not remove $NAME; remove it by hand"
  fi
  rm -rf -- "$WORK"
  exit "$rc"
}
trap remove_container EXIT

# --- image -----------------------------------------------------------------------------
image="${DRILL_PG_IMAGE:-}"
if [[ -z "$image" ]]; then
  pg_id="$PG_CONTAINER"
  if [[ -z "$pg_id" ]]; then
    pg_id="$(docker compose --project-directory "$PG_COMPOSE_DIR" ps -q "$PG_SERVICE" | head -n 1)"
  fi
  [[ -n "$pg_id" ]] || die "cannot find the production Postgres container; set DRILL_PG_IMAGE" 3
  image="$(docker inspect -f '{{.Config.Image}}' "$pg_id")"
fi
[[ "$image" =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]] || die "invalid drill image: $image" 2

# --- read throttle on the backup disk ----------------------------------------------------
throttle=()
if [[ "$DRILL_READ_MBPS" != 0 ]]; then
  dev="${DRILL_READ_DEVICE:-}"
  if [[ -z "$dev" ]]; then
    part="$(df --output=source -- "$SRC" | tail -n 1)"
    parent=""
    if [[ "$part" == /dev/* ]] && command -v lsblk >/dev/null 2>&1; then
      parent="$(lsblk -no pkname -- "$part" 2>/dev/null | head -n 1)"
    fi
    if [[ -n "$parent" ]]; then dev="/dev/$parent"; else dev="$part"; fi
  fi
  [[ "$dev" == /dev/* ]] ||
    die "cannot tell which disk holds $SRC (got '$dev'); set DRILL_READ_DEVICE" 3
  throttle=(--device-read-bps "$dev:${DRILL_READ_MBPS}mb")
fi

# --- start --------------------------------------------------------------------------------
log "drill $STAMP: starting $NAME ($image, --network none, ${DRILL_MEMORY} RAM, ${DRILL_CPUS} CPU, read cap ${DRILL_READ_MBPS} MB/s)"
STARTED=1 # from here on the container may exist and is ours to remove
docker run -d --rm --pull never --name "$NAME" --label purpose=aureon-restore-drill \
  --network none --memory "$DRILL_MEMORY" --cpus "$DRILL_CPUS" "${throttle[@]}" \
  -e POSTGRES_HOST_AUTH_METHOD=trust -v "$SRC:/backup:ro" "$image" >/dev/null

dq() { docker exec -i "$NAME" "$@"; }
dpsql() {
  local db="$1"
  shift
  dq psql -X -q -At -v ON_ERROR_STOP=1 -U postgres -d "$db" "$@"
}

# The image's first start runs a socket-only init server and then restarts; TCP on
# 127.0.0.1 answers only once the real server is up.
ready=0
for ((i = 0; i < DRILL_READY_SECONDS; i++)); do
  if dq pg_isready -q -h 127.0.0.1 -U postgres -d postgres >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
[[ "$ready" == 1 ]] || die "drill Postgres did not become ready in ${DRILL_READY_SECONDS}s" 3

checksums=false
log "verifying checksums inside $NAME"
if dq sh -c 'cd /backup && sha256sum -c --quiet SHA256SUMS' >"$WORK/checksums.out" 2>&1; then
  checksums=true
else
  die "checksum verification failed: $(head -c 400 "$WORK/checksums.out")" 3
fi

# --- roles, extensions, database --------------------------------------------------------
manifest_value() {
  python3 - "$SRC/MANIFEST.json" "$1" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
print((m.get("catalog") or {}).get(sys.argv[2], ""))
PY
}
format="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("format", 1))' "$SRC/MANIFEST.json")"
owner_opts=()
if [[ "$format" -lt 2 ]]; then
  # Format-1 manifests record no roles or catalog: restore without owners/privileges and
  # report the catalog as not checked.
  log "manifest format $format: no catalog recorded; restoring without owners and privileges"
  owner_opts=(--no-owner --no-privileges)
fi
roles="$(manifest_value roles)"
extensions="$(manifest_value extensions)"
{
  IFS=',' read -r -a role_list <<<"$roles"
  for r in "${role_list[@]}"; do
    [[ -n "$r" && "$r" != postgres ]] || continue
    [[ "$r" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || die "unexpected role name in manifest: $r" 3
    # idempotent: some images create roles of their own at first start
    printf "SELECT 'CREATE ROLE \"%s\" NOLOGIN;' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '%s')\n\\gexec\n" "$r" "$r"
  done
} >"$WORK/roles.sql"
dpsql postgres -f - <"$WORK/roles.sql"
dpsql postgres -c "CREATE DATABASE \"$DB\" TEMPLATE template0"
{
  IFS=',' read -r -a ext_list <<<"$extensions"
  for e in "${ext_list[@]}"; do
    [[ -n "$e" ]] || continue
    [[ "$e" =~ ^[a-z_][a-z0-9_]*:[a-z_][a-z0-9_]*$ ]] || die "unexpected extension in manifest: $e" 3
    printf 'CREATE SCHEMA IF NOT EXISTS "%s";\n' "${e#*:}"
    printf 'CREATE EXTENSION IF NOT EXISTS "%s" SCHEMA "%s";\n' "${e%%:*}" "${e#*:}"
  done
} >"$WORK/extensions.sql"
dpsql "$DB" -f - <"$WORK/extensions.sql"

restore_errors=0
if [[ -s "$SRC/public-functions.sql" ]]; then
  log "restoring public helper functions"
  { echo "SET check_function_bodies = off;"; cat -- "$SRC/public-functions.sql"; } |
    dpsql "$DB" -f - >/dev/null 2>"$WORK/functions.err" || restore_errors=$((restore_errors + 1))
fi
for dump in db-schemas.dump db-public.dump; do
  log "pg_restore $dump (with owners and privileges)"
  if ! dq pg_restore "${owner_opts[@]}" -U postgres -d "$DB" "/backup/$dump" >>"$WORK/restore.err" 2>&1; then
    restore_errors=$((restore_errors + 1))
    log "pg_restore reported errors for $dump"
  fi
done

# --- compare ----------------------------------------------------------------------------
log "row counts, revision and catalog on the drill database"
{ owned_table_count_sql; row_count_sql; } | dpsql "$DB" -f - >"$WORK/counts.txt" ||
  echo "COUNT QUERY FAILED" >>"$WORK/counts.txt"
dpsql "$DB" -c 'SELECT version_num FROM public.aureon_alembic_version' >"$WORK/revision.txt" ||
  : >"$WORK/revision.txt"
catalog_sql | dpsql "$DB" -f - >"$WORK/catalog.txt" || : >"$WORK/catalog.txt"
rev="$(head -n 1 "$WORK/revision.txt")"
known_rev=false
if [[ "$rev" =~ ^[A-Za-z0-9_]+$ ]] &&
  grep -Eqs "^revision(: str)? = ['\"]${rev}['\"]" "$AUREON_DIR"/alembic/versions/*.py; then
  known_rev=true
fi

mkdir -p "$BACKUP_DIR/drills"
REPORT="$BACKUP_DIR/drills/drill-$STAMP.json"
CHECKSUMS="$checksums" KNOWN_REV="$known_rev" RESTORE_ERRORS="$restore_errors" IMAGE="$image" \
  NAME="$NAME" READ_MBPS="$DRILL_READ_MBPS" \
  python3 - "$SRC/MANIFEST.json" "$WORK" "$REPORT" <<'PY'
import json, os, sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text())
work, report = Path(sys.argv[2]), Path(sys.argv[3])
lines = (work / "counts.txt").read_text().splitlines()
count_failed = "COUNT QUERY FAILED" in lines or not lines
tables_present = int(lines[0]) if lines and lines[0].isdigit() else None
restored = {}
for line in lines[1:]:
    if "|" in line:
        name, n = line.rsplit("|", 1)
        restored[name] = int(n)
expected = manifest.get("row_counts", {})
mismatches = {
    t: {"expected": n, "restored": restored.get(t)} for t, n in expected.items() if restored.get(t) != n
}
extra = sorted(set(restored) - set(expected))
catalog = {}
for line in (work / "catalog.txt").read_text().splitlines():
    if "|" in line:
        k, v = line.split("|", 1)
        catalog[k] = v
want_catalog = manifest.get("catalog")
catalog_diff = None
if want_catalog is not None:
    keys = sorted(set(want_catalog) | set(catalog))
    catalog_diff = {
        k: {"expected": want_catalog.get(k), "restored": catalog.get(k)}
        for k in keys
        if want_catalog.get(k) != catalog.get(k)
    }
rev = (work / "revision.txt").read_text().strip() or None
want_rev = manifest.get("alembic_revision")
errors = int(os.environ["RESTORE_ERRORS"])
err_text = ""
for name in ("functions.err", "restore.err"):
    f = work / name
    if f.exists():
        err_text += f.read_text()
result = {
    "mode": "isolated",
    "backup": manifest.get("created_at"),
    "manifest_format": manifest.get("format"),
    "snapshot": manifest.get("snapshot"),
    "container": os.environ["NAME"],
    "image": os.environ["IMAGE"],
    "read_cap_mb_per_s": int(os.environ["READ_MBPS"]),
    "checksums_ok": os.environ["CHECKSUMS"] == "true",
    "restore_errors": errors,
    "restore_error_lines": [l for l in err_text.splitlines() if "error" in l.lower()][:20],
    "alembic_current": rev,
    "alembic_expected": want_rev,
    "alembic_known_to_checkout": os.environ["KNOWN_REV"] == "true",
    "tables_checked": len(expected),
    "tables_restored": tables_present,
    "rows_expected": sum(expected.values()),
    "rows_restored": sum(v for k, v in restored.items() if k in expected),
    "mismatches": mismatches,
    "extra_tables": extra,
    "catalog_checked": want_catalog is not None,
    "catalog_mismatches": catalog_diff,
}
result["passed"] = (
    result["checksums_ok"]
    and errors == 0
    and not count_failed
    and bool(expected)
    and not mismatches
    and not extra
    and tables_present == len(expected)
    and rev is not None
    and rev == want_rev
    and result["alembic_known_to_checkout"]
    and (want_catalog is None or not catalog_diff)
)
report.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
print(json.dumps(result, indent=2, sort_keys=True))
sys.exit(0 if result["passed"] else 1)
PY
log "drill passed; report $REPORT"
