# shellcheck shell=bash
# Shared helpers for scripts/ops/*.sh. Sourced, never executed.
#
# Configuration comes from the environment, optionally from scripts/ops/ops.env (see
# ops.env.example). Never from the app's .env: these scripts need no application secret.
# Postgres is reached INSIDE its own container (local socket), so no port is published and
# no password crosses the command line.

OPS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OPS_ENV_FILE="${OPS_ENV_FILE:-$OPS_DIR/ops.env}"
if [[ -f "$OPS_ENV_FILE" ]]; then
  # shellcheck source=/dev/null
  source "$OPS_ENV_FILE"
fi

DATA_ROOT="${DATA_ROOT:-/mnt/spasta-data}"
DATA_ROOT_MARKER="${DATA_ROOT_MARKER:-.spasta-data-mounted}"
BACKUP_DIR="${BACKUP_DIR:-$DATA_ROOT/backups/aureon}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
# DATA_ROOT subdirectories archived with each backup (missing ones are skipped).
BACKUP_DATA_DIRS="${BACKUP_DATA_DIRS:-images finance-attachments profile-images}"
# Functions the legacy finance tables use as column defaults (dumped so a restore into a
# fresh database can recreate those tables).
BACKUP_PUBLIC_FUNCTIONS="${BACKUP_PUBLIC_FUNCTIONS:-astra_uid}"
# This app's compose project (for `docker compose run migrate` in the drill).
AUREON_DIR="${AUREON_DIR:-$(cd "$OPS_DIR/../.." && pwd)}"

# How to reach Postgres. Default: `docker compose exec -T` on the existing private-ai compose
# project. Set PG_CONTAINER instead to use `docker exec -i <container>`.
PG_COMPOSE_DIR="${PG_COMPOSE_DIR:-/opt/private-ai}"
PG_SERVICE="${PG_SERVICE:-postgres}"
PG_CONTAINER="${PG_CONTAINER:-}"
PG_USER="${PG_USER:-postgres}"
PG_DB="${PG_DB:-spasta}"

# Schemas this app owns (alembic/versions) and the public tables it reads or writes.
# Phase 22: + github (Phase 15 tables) and spasta (reserved, created by deploy/sql/roles.sql).
# Phase 4 deploy (2026-12-25): + every other schema the app owns (roles.sql DML schemas),
# which nightly backups had missed: aureon devops orch music plugins fitness places learning
# builder. pg_dump -n skips a schema that does not exist yet (builder before migration 0052).
OWNED_SCHEMAS=(core audit ai agents trading dhan mt5 github spasta aureon devops orch music
  plugins fitness places learning builder profile studio)
PUBLIC_TABLES=(trades expenses secured astra_documents portfolio_profiles aureon_alembic_version)

# Status of the last backup run (read by the scheduler's alerts_dispatch task; no secrets).
BACKUP_STATUS_FILE="${BACKUP_STATUS_FILE:-$DATA_ROOT/ops-status/backup.json}"

# shellcheck disable=SC2034  # used by backup.sh
BACKUP_NAME_RE='^aureon-[0-9]{8}T[0-9]{6}Z$'
DB_NAME_RE='^[a-z_][a-z0-9_]{0,62}$'

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() {
  log "ERROR: $*"
  exit "${2:-1}"
}

utc_stamp() { date -u +%Y%m%dT%H%M%SZ; }

# Run a command inside the Postgres container. stdin is passed through.
pg_exec() {
  if [[ -n "$PG_CONTAINER" ]]; then
    docker exec -i "$PG_CONTAINER" "$@"
  else
    docker compose --project-directory "$PG_COMPOSE_DIR" exec -T "$PG_SERVICE" "$@"
  fi
}

# psql against a database, unaligned/tuples-only, stop on the first error.
psql_q() {
  local db="$1"
  shift
  pg_exec psql -X -q -At -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$db" "$@"
}

require_cmd() {
  local c
  for c in "$@"; do
    command -v "$c" >/dev/null 2>&1 || die "required command not found: $c"
  done
}

# Absolute, symlink-resolved path (the path need not exist yet).
real_path() { realpath -m -- "$1"; }

# True when $1 is strictly inside directory $2 (both resolved).
path_is_under() {
  local child parent
  child="$(real_path "$1")"
  parent="$(real_path "$2")"
  [[ "$parent" != "/" && "$child" != "$parent" && "$child" == "$parent"/* ]]
}

require_hdd() {
  [[ -f "$DATA_ROOT/$DATA_ROOT_MARKER" ]] ||
    die "HDD not mounted: marker $DATA_ROOT/$DATA_ROOT_MARKER is missing" 4
}

# BACKUP_DIR must live on the HDD (under DATA_ROOT) unless explicitly allowed.
require_backup_dir() {
  if [[ "${BACKUP_ALLOW_OUTSIDE_DATA_ROOT:-0}" != "1" ]] && ! path_is_under "$BACKUP_DIR" "$DATA_ROOT"; then
    die "BACKUP_DIR ($BACKUP_DIR) is not under DATA_ROOT ($DATA_ROOT)" 4
  fi
  [[ "$(real_path "$BACKUP_DIR")" != "/" ]] || die "BACKUP_DIR must not be /" 4
}

valid_db_name() { [[ "$1" =~ $DB_NAME_RE ]]; }

# 'a','b','c' from fixed identifiers (constants above; never user input).
sql_list() {
  local IFS=,
  local joined="$*"
  printf "'%s'" "${joined//,/\',\'}"
}

# SQL printing "schema.table|<exact count>" for every table this app owns (psql \gexec).
row_count_sql() {
  local schemas tables
  schemas="$(sql_list "${OWNED_SCHEMAS[@]}")"
  tables="$(sql_list "${PUBLIC_TABLES[@]}")"
  cat <<SQL
SELECT format('SELECT %L || ''|'' || count(*) FROM %I.%I',
              n.nspname || '.' || c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND (n.nspname IN ($schemas) OR (n.nspname = 'public' AND c.relname IN ($tables)))
ORDER BY 1
\\gexec
SQL
}

# Absolute path of a backup folder: "latest", a folder name under BACKUP_DIR, or a path.
resolve_backup() {
  local src="$1"
  if [[ "$src" == "latest" ]]; then
    src="$(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name 'aureon-*' \
      -exec test -f '{}/MANIFEST.json' ';' -print 2>/dev/null |
      grep -E '/aureon-[0-9]{8}T[0-9]{6}Z$' | sort | tail -n 1 || true)"
    [[ -n "$src" ]] || die "no backups found in $BACKUP_DIR" 3
  elif [[ "$src" != */* ]]; then
    src="$BACKUP_DIR/$src"
  fi
  real_path "$src"
}

# WHERE condition (on n = pg_namespace, c = pg_class) for the relations this app owns.
owned_rel_cond() {
  local schemas tables
  schemas="$(sql_list "${OWNED_SCHEMAS[@]}")"
  tables="$(sql_list "${PUBLIC_TABLES[@]}")"
  printf "(n.nspname IN (%s) OR (n.nspname = 'public' AND c.relname IN (%s)))" "$schemas" "$tables"
}

# SQL printing "key|value" lines that fingerprint the schema of everything this app owns:
# table count per schema, and sha-like digests of constraints, indexes, triggers, functions,
# policies, owners, privileges (relations, columns, schemas, functions, default privileges)
# and the roles they name. Grantors are left out (a restore re-grants as the owner).
# Expressions are normalised (type casts, parentheses and spaces removed): a dump and reload
# re-parses e.g. `x IN ('a','b')` into a differently-cast but equivalent ANY(ARRAY[...]).
# backup.sh records it in the manifest; restore-drill.sh compares the restored database.
catalog_sql() {
  local rel schemas
  rel="$(owned_rel_cond)"
  schemas="$(sql_list "${OWNED_SCHEMAS[@]}")"
  cat <<SQL
-- catalog fingerprint
WITH rel AS (
  SELECT c.oid, n.nspname, c.relname, c.relkind, c.relacl, c.relowner,
         c.relrowsecurity, c.relforcerowsecurity
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE $rel AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
), fn AS (
  SELECT p.oid, n.nspname, p.proname, p.proacl, p.proowner
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname IN ($schemas)
), lines(k, v) AS (
  SELECT 'schemas', string_agg(nspname, ',' ORDER BY nspname)
    FROM pg_namespace WHERE nspname IN ($schemas)
  UNION ALL
  SELECT 'extensions', string_agg(e.extname || ':' || n.nspname, ',' ORDER BY e.extname)
    FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname <> 'plpgsql'
  UNION ALL
  SELECT 'tables.' || nspname, count(*)::text FROM rel WHERE relkind IN ('r', 'p') GROUP BY nspname
  UNION ALL
  SELECT 'constraints', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT r.nspname || '.' || r.relname || ' ' || k.conname || ' ' || regexp_replace(regexp_replace(pg_get_constraintdef(k.oid), '::[a-z_]+( [a-z_]+)*(\[\])?', '', 'g'), '[() ]', '', 'g')
    FROM pg_constraint k JOIN rel r ON r.oid = k.conrelid) q(x)
  UNION ALL
  SELECT 'indexes', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT regexp_replace(regexp_replace(pg_get_indexdef(i.indexrelid), '::[a-z_]+( [a-z_]+)*(\[\])?', '', 'g'), '[() ]', '', 'g') FROM pg_index i JOIN rel r ON r.oid = i.indrelid) q(x)
  UNION ALL
  SELECT 'triggers', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT regexp_replace(regexp_replace(pg_get_triggerdef(t.oid), '::[a-z_]+( [a-z_]+)*(\[\])?', '', 'g'), '[() ]', '', 'g') FROM pg_trigger t JOIN rel r ON r.oid = t.tgrelid
    WHERE NOT t.tgisinternal) q(x)
  UNION ALL
  SELECT 'functions', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT nspname || '.' || proname || ' ' || md5(pg_get_functiondef(oid)) FROM fn) q(x)
  UNION ALL
  SELECT 'policies', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT r.nspname || '.' || r.relname || ' ' || p.polname || ' ' || p.polcmd::text || ' '
           || p.polpermissive::text || ' ' || regexp_replace(regexp_replace(coalesce(pg_get_expr(p.polqual, p.polrelid), ''), '::[a-z_]+( [a-z_]+)*(\[\])?', '', 'g'), '[() ]', '', 'g') || ' '
           || regexp_replace(regexp_replace(coalesce(pg_get_expr(p.polwithcheck, p.polrelid), ''), '::[a-z_]+( [a-z_]+)*(\[\])?', '', 'g'), '[() ]', '', 'g') || ' '
           || coalesce((SELECT string_agg(rn, ',' ORDER BY rn) FROM (SELECT coalesce(
                          pg_get_userbyid(nullif(x, 0)), 'PUBLIC') FROM unnest(p.polroles) x) z(rn)), '')
    FROM pg_policy p JOIN rel r ON r.oid = p.polrelid
    UNION ALL
    SELECT 'rls ' || nspname || '.' || relname || ' ' || relforcerowsecurity::text
    FROM rel WHERE relrowsecurity) q(x)
  UNION ALL
  SELECT 'owners', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT 'rel ' || nspname || '.' || relname || ' ' || pg_get_userbyid(relowner) FROM rel
    UNION ALL SELECT 'fn ' || nspname || '.' || proname || ' ' || pg_get_userbyid(proowner) FROM fn
    UNION ALL SELECT 'schema ' || nspname || ' ' || pg_get_userbyid(nspowner)
      FROM pg_namespace WHERE nspname IN ($schemas)) o(x)
  UNION ALL
  SELECT 'privileges', md5(coalesce(string_agg(x, E'\n' ORDER BY x), '')) FROM (
    SELECT 'rel ' || r.nspname || '.' || r.relname || ' ' || coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC')
           || ' ' || a.privilege_type || ' ' || a.is_grantable
      FROM rel r, aclexplode(r.relacl) a
    UNION ALL
    SELECT 'col ' || r.nspname || '.' || r.relname || '.' || att.attname || ' '
           || coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC') || ' ' || a.privilege_type
      FROM rel r JOIN pg_attribute att ON att.attrelid = r.oid, aclexplode(att.attacl) a
    UNION ALL
    SELECT 'schema ' || n.nspname || ' ' || coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC')
           || ' ' || a.privilege_type
      FROM pg_namespace n, aclexplode(n.nspacl) a WHERE n.nspname IN ($schemas)
    UNION ALL
    SELECT 'fn ' || f.nspname || '.' || f.proname || ' '
           || coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC') || ' ' || a.privilege_type
      FROM fn f, aclexplode(f.proacl) a
    UNION ALL
    SELECT 'default ' || pg_get_userbyid(d.defaclrole) || ' ' || coalesce(n.nspname, '*') || ' '
           || d.defaclobjtype::text || ' ' || coalesce(pg_get_userbyid(nullif(a.grantee, 0)), 'PUBLIC')
           || ' ' || a.privilege_type
      FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace,
           aclexplode(d.defaclacl) a
      WHERE n.nspname IS NULL OR n.nspname IN ($schemas)) p(x)
  UNION ALL
  SELECT 'roles', string_agg(DISTINCT rolname, ',' ORDER BY rolname) FROM (
    SELECT pg_get_userbyid(relowner) FROM rel
    UNION SELECT pg_get_userbyid(proowner) FROM fn
    UNION SELECT pg_get_userbyid(a.grantee) FROM rel r, aclexplode(r.relacl) a WHERE a.grantee <> 0
    UNION SELECT pg_get_userbyid(a.grantee) FROM pg_namespace n, aclexplode(n.nspacl) a
      WHERE n.nspname IN ($schemas) AND a.grantee <> 0
    UNION SELECT pg_get_userbyid(d.defaclrole) FROM pg_default_acl d
    UNION SELECT pg_get_userbyid(a.grantee) FROM pg_default_acl d, aclexplode(d.defaclacl) a
      WHERE a.grantee <> 0
    UNION SELECT pg_get_userbyid(x) FROM pg_policy p JOIN rel r ON r.oid = p.polrelid,
      unnest(p.polroles) x WHERE x <> 0
  ) rr(rolname)
)
SELECT k || '|' || coalesce(v, '') FROM lines ORDER BY k;
SQL
}

# SQL printing the number of tables row_count_sql counts (the counts must cover all of them).
owned_table_count_sql() {
  printf "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND %s;\n" "$(owned_rel_cond)"
}
