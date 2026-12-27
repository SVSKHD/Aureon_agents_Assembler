"""Phase 5 (B-11): re-applying deploy/sql/roles.sql must never change a privilege the
migrations set.

Production history: the roles exist, then the migrator runs each new migration, then an
operator may re-run roles.sql. Migrations 0045/0047/0049/0052 narrow grants (append-only
tables, status-only updates). Before Phase 5, roles.sql's generic per-schema DML grant widened
four of them again (orch.control_requests, orch.side_effects, plugins.artifacts,
plugins.lifecycle_requests).

This test replays that history on a scratch database:
* apply roles.sql to the empty database (it creates the roles);
* migrate to 0044 as the migrator, as the `migrate` service does in production (it owns every
  app table and function there);
* apply roles.sql again (an operator's run before Phase 3);
* migrate to head as the migrator, so the narrowing migrations run with the roles present;
* snapshot every privilege;
* re-apply roles.sql;
* compare.

Rules:
* No privilege on an existing object (relation, column, schema, database) may be added for
  the app, the audit writer or PUBLIC.
* Nothing may be removed.
* roles.sql may only *complete* the state:
  * SELECT/USAGE for the read-only role;
  * default privileges for future tables in schemas created since the last run (production
    has no `builder` defaults yet). These must stay fail-closed: never DELETE or TRUNCATE for
    the app in the guarded schemas, and never UPDATE in `builder` or `audit`.

Any future migration that narrows a grant without a matching roles.sql rule fails here."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.conftest import TEST_DATABASE_URL
from tests.test_db_roles import ROOT, Cluster, _apply, _psql

#: Every privilege the four roles (and PUBLIC) hold, one line each: relations (table and
#: column level), schemas, sequences, the database and the migrator's default privileges.
SNAPSHOT_SQL = """
WITH roles AS (SELECT unnest(ARRAY[{roles}]) AS r),
rel AS (
  SELECT 'rel ' || n.nspname || '.' || c.relname || ' ' ||
         coalesce(g.rolname, 'PUBLIC') || ' ' || a.privilege_type AS line
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault(
      CASE WHEN c.relkind = 'S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner))) a
  LEFT JOIN pg_roles g ON g.oid = a.grantee
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    AND n.nspname NOT LIKE 'pg_temp%' AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
    AND (a.grantee = 0 OR g.rolname IN (SELECT r FROM roles))
),
col AS (
  SELECT 'col ' || n.nspname || '.' || c.relname || '.' || at.attname || ' ' ||
         coalesce(g.rolname, 'PUBLIC') || ' ' || a.privilege_type
  FROM pg_attribute at JOIN pg_class c ON c.oid = at.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(at.attacl) a
  LEFT JOIN pg_roles g ON g.oid = a.grantee
  WHERE at.attacl IS NOT NULL AND NOT at.attisdropped
    AND (a.grantee = 0 OR g.rolname IN (SELECT r FROM roles))
),
sch AS (
  SELECT 'schema ' || n.nspname || ' ' || coalesce(g.rolname, 'PUBLIC') || ' ' ||
         a.privilege_type
  FROM pg_namespace n
  CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
  LEFT JOIN pg_roles g ON g.oid = a.grantee
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    AND n.nspname NOT LIKE 'pg_temp%' AND n.nspname NOT LIKE 'pg_toast_temp%'
    AND (a.grantee = 0 OR g.rolname IN (SELECT r FROM roles))
),
dflt AS (
  SELECT 'default ' || coalesce(n.nspname, '*') || ' ' || d.defaclobjtype::text || ' ' ||
         coalesce(g.rolname, 'PUBLIC') || ' ' || a.privilege_type
  FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
  CROSS JOIN LATERAL aclexplode(d.defaclacl) a
  LEFT JOIN pg_roles g ON g.oid = a.grantee
  WHERE (a.grantee = 0 OR g.rolname IN (SELECT r FROM roles))
),
db AS (
  SELECT 'database ' || coalesce(g.rolname, 'PUBLIC') || ' ' || a.privilege_type
  FROM pg_database d
  CROSS JOIN LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
  LEFT JOIN pg_roles g ON g.oid = a.grantee
  WHERE d.datname = current_database()
    AND (a.grantee = 0 OR g.rolname IN (SELECT r FROM roles))
)
SELECT line FROM rel UNION ALL SELECT * FROM col UNION ALL SELECT * FROM sch
UNION ALL SELECT * FROM dflt UNION ALL SELECT * FROM db ORDER BY 1
"""


#: The last revision before the first grant-narrowing migration (0045).
BEFORE_NARROWING = "0044"


def snapshot(c: Cluster) -> list[str]:
    roles = ", ".join(f"'{r}'" for r in c.roles.values())
    out = _psql(c.admin, SNAPSHOT_SQL.format(roles=roles))
    # Role names differ per run; compare by role kind.
    lines = out.splitlines()
    for kind, name in c.roles.items():
        lines = [ln.replace(f" {name} ", f" <{kind}> ") for ln in lines]
    return sorted(lines)


def _alembic(target: str, env: dict[str, str]) -> None:
    r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", target], cwd=ROOT,
                       env={**os.environ, **env}, capture_output=True, text=True)  # fmt: skip
    assert r.returncode == 0, r.stderr[-3000:]


@pytest.fixture(scope="module")
def replayed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    """A database whose grants came about the production way."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set (run `make test-db`)")
    base = TEST_DATABASE_URL.replace("+asyncpg", "")
    server = base.rsplit("/", 1)[0]
    tag = f"d{os.getpid()}_{uuid.uuid4().hex[:6]}"
    db = f"aureon_drift_{tag}"
    roles = {k: f"t{tag}_{k}" for k in ("app", "migrator", "readonly", "audit_writer")}
    passwords = {k: uuid.uuid4().hex + "Aa" for k in ("app", "migrator", "readonly")}
    _psql(f"{server}/postgres", f'CREATE DATABASE "{db}"')
    c = Cluster(f"{server}/{db}", db, roles, passwords)
    tmp = tmp_path_factory.mktemp("drift")
    try:
        r = _apply(c, tmp / "first", AUREON_APP_DB_PASSWORD=passwords["app"],
                   AUREON_MIGRATOR_DB_PASSWORD=passwords["migrator"],
                   AUREON_READONLY_DB_PASSWORD=passwords["readonly"])  # fmt: skip
        assert r.returncode == 0, r.stderr
        as_migrator = {"DATABASE_URL": c.url("app"), "MIGRATIONS_DATABASE_URL": c.url("migrator")}
        _alembic(BEFORE_NARROWING, as_migrator)
        r = _apply(c, tmp / "second")  # the operator's run after those migrations
        assert r.returncode == 0, r.stderr
        _alembic("head", as_migrator)  # 0045.. narrow grants with the roles present
        yield c
    finally:
        _psql(f"{server}/postgres", f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        for name in roles.values():
            _psql(f"{server}/postgres", f'DROP ROLE IF EXISTS "{name}"')


@pytest.mark.db
def test_reapplying_roles_sql_changes_no_privilege(replayed: Cluster, tmp_path: Path) -> None:
    before = snapshot(replayed)
    assert len(before) > 500  # the snapshot really covers the schema
    r = _apply(replayed, tmp_path / "again")
    assert r.returncode == 0, r.stderr
    after = snapshot(replayed)
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    widened = [ln for ln in added if not _completion(ln)]
    report = "\n".join(["widened by roles.sql:", *widened, "narrowed by roles.sql:", *removed])
    assert not widened and not removed, report


#: Schemas whose future tables must stay fail-closed for the app, and what the app must never
#: get there by default.
GUARDED_DEFAULTS = {
    "audit": {"UPDATE", "DELETE", "TRUNCATE"},
    "builder": {"UPDATE", "DELETE", "TRUNCATE"},
    "plugins": {"DELETE", "TRUNCATE"},
}


def _completion(line: str) -> bool:
    """An addition that completes the state without widening an existing object."""
    kind, obj, *_, who, priv = line.split(" ")
    if who == "<readonly>":
        return priv in {"SELECT", "USAGE"}
    if kind != "default":
        return False
    if who == "<app>":
        return priv not in GUARDED_DEFAULTS.get(obj, {"TRUNCATE", "REFERENCES", "TRIGGER"})
    return False


@pytest.mark.db
def test_the_narrowed_tables_stay_narrow(replayed: Cluster) -> None:
    """The four grants B-11 found widened, checked by name (the snapshot test proves the
    general rule; this one documents the intent)."""
    app = replayed.roles["app"]
    expect = {
        ("orch.control_requests", "UPDATE"): "f",
        ("orch.control_requests", "DELETE"): "f",
        ("orch.side_effects", "DELETE"): "f",
        ("orch.side_effects", "UPDATE"): "t",
        ("plugins.artifacts", "UPDATE"): "f",
        ("plugins.artifacts", "DELETE"): "f",
        ("plugins.lifecycle_requests", "UPDATE"): "f",
        ("plugins.lifecycle_requests", "DELETE"): "f",
        ("builder.ai_reservations", "UPDATE"): "f",  # Phase 5 (0056): settlement columns only
        ("builder.ai_reservations", "DELETE"): "f",
        ("orch.workflow_ai_policies", "DELETE"): "f",  # Phase 5 (0057): no silent re-enable
        ("orch.workflow_ai_policies", "UPDATE"): "t",
        ("ai.blob_objects", "DELETE"): "f",  # Phase 5 (0058): tombstones only
    }
    for (table, priv), want in expect.items():
        got = _psql(replayed.admin, f"SELECT has_table_privilege('{app}', '{table}', '{priv}')")
        assert got == want, (table, priv)
        assert (
            _psql(replayed.admin, f"SELECT has_table_privilege('{app}', '{table}', 'INSERT')")
            == "t"
        ), table


@pytest.mark.db
def test_reservation_settlement_columns_survive_reapplying(
    replayed: Cluster, tmp_path: Path
) -> None:
    """roles.sql revokes the table-level UPDATE on builder.ai_reservations, which also drops
    column grants; the four settlement columns must be granted again, nothing else."""
    assert _apply(replayed, tmp_path / "again").returncode == 0
    app = replayed.roles["app"]
    for col, want in {"state": "t", "usage_id": "t", "call_id": "t", "settled_at": "t",
                      "owner_user_id": "f", "day": "f", "purpose": "f"}.items():  # fmt: skip
        got = _psql(
            replayed.admin,
            f"SELECT has_column_privilege('{app}', 'builder.ai_reservations', '{col}', 'UPDATE')",
        )
        assert got == want, col
