"""Migration 0051 (Phase 4 builder schema): rollback keeps builder data, re-upgrade restores it,
proposal content stays immutable, the new approval policies need a second person, and the
budget CHECK accepts 'builder' only while 0051 is applied. Runs on a scratch database of the
test cluster."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.db

ROOT = Path(__file__).resolve().parents[1]
KEEP = "aureon_rollback_kept"
U = "00000000-0000-4000-8000-0000000051a1"
R = "00000000-0000-4000-8000-0000000051b1"
WP = "00000000-0000-4000-8000-0000000051c1"
PP = "00000000-0000-4000-8000-0000000051d1"
TABLES = ("requirements", "workflow_proposals", "plugin_proposals", "ai_calls",
          "requirement_mappings", "write_requests")  # fmt: skip


def _psql(url: str, sql: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", url, "-c", sql],
        capture_output=True, text=True, check=check,
    )  # fmt: skip


def _q(url: str, sql: str) -> str:
    return _psql(url, sql).stdout.strip()


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url, "MIGRATIONS_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=600,
    )  # fmt: skip


SEED = f"""
INSERT INTO core.users (id, email, password_hash, role_id)
  VALUES ('{U}', 'p4-0051@example.invalid', 'x', (SELECT min(id) FROM core.roles));
INSERT INTO orch.workflows (id, title, created_by) VALUES ('builder.p4', 'p4', 'test');
INSERT INTO orch.workflow_versions (workflow_id, version, definition, sha256, created_by,
  schema_version) VALUES ('builder.p4', 1, '{{"id": "builder.p4"}}', repeat('1', 64), 'test', 2);
INSERT INTO builder.requirements (id, owner_user_id, idempotency_key, request_digest, text,
  ai_mode, requirement_key, outcome, resolution, correlation_id)
  VALUES ('{R}', '{U}', 'k1', repeat('d', 64), 'compare products', 'off', repeat('k', 64),
  'compose', '{{"outcome": "compose"}}', gen_random_uuid());
INSERT INTO builder.workflow_proposals (id, requirement_id, owner_user_id, revision, origin,
  definition, definition_sha256, compile, status)
  VALUES ('{WP}', '{R}', '{U}', 1, 'compose', '{{"steps": []}}', repeat('a', 64),
  '{{"ok": true}}', 'valid');
INSERT INTO builder.plugin_proposals (id, requirement_id, owner_user_id, gap_key, revision,
  spec, spec_sha256, stage) VALUES ('{PP}', '{R}', '{U}', 'gap.x', 1, '{{"name": "x"}}',
  repeat('s', 64), 'spec_ready');
INSERT INTO builder.ai_calls (owner_user_id, requirement_id, purpose, reason, result,
  error_code) VALUES ('{U}', '{R}', 'workflow_generation', 'novel_composition', 'blocked',
  'request_ai_off');
INSERT INTO builder.requirement_mappings (requirement_key, workflow_id, workflow_version,
  source_proposal_id) VALUES (repeat('k', 64), 'builder.p4', 1, '{WP}');
INSERT INTO builder.write_requests (owner_user_id, idempotency_key, action, request_digest,
  result_kind, result_id) VALUES ('{U}', 'k1', 'create_requirement', repeat('d', 64),
  'requirement', '{R}');
"""

EXTERNAL_FK_COUNT = (
    "SELECT count(*) FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace JOIN pg_class r ON r.oid = c.confrelid "
    "JOIN pg_namespace rn ON rn.oid = r.relnamespace "
    "WHERE c.contype = 'f' AND n.nspname = 'builder' AND rn.nspname <> n.nspname"
)

DIGEST = " || ".join(
    f"coalesce((SELECT md5(string_agg(t::text, '|' ORDER BY t::text)) FROM {{s}}.{{p}}{t} t), '-')"
    for t in TABLES
)


def _digest(pg: str, schema: str, prefix: str = "") -> str:
    return _q(pg, "SELECT " + DIGEST.format(s=schema, p=prefix))


@pytest.fixture
def scratch() -> str:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    server = TEST_DATABASE_URL.replace("+asyncpg", "").rsplit("/", 1)[0]
    name = f"aureon_p4_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    _psql(f"{server}/postgres", f'CREATE DATABASE "{name}"')
    try:
        yield TEST_DATABASE_URL.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _psql(f"{server}/postgres", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_0051_rollback_keeps_and_reupgrade_restores_builder_data(scratch: str) -> None:
    pg = scratch.replace("+asyncpg", "")
    up = _alembic(scratch, "upgrade", "0051")
    assert up.returncode == 0, up.stderr[-3000:]
    _psql(pg, SEED)
    # A static report is set once: a stored verdict cannot be swapped for another.
    _psql(pg, f"UPDATE builder.plugin_proposals SET static_report = '{{\"passed\": false}}' "
              f"WHERE id = '{PP}'")  # fmt: skip
    bad = _psql(pg, "UPDATE builder.plugin_proposals SET static_report = '{\"passed\": true}' "
                    f"WHERE id = '{PP}'", check=False)  # fmt: skip
    assert bad.returncode != 0 and "immutable" in bad.stderr
    # An AI call record is append-only except one link, NULL -> proposal, set once.
    bad = _psql(pg, "UPDATE builder.ai_calls SET reason = 'x'", check=False)
    assert bad.returncode != 0 and "immutable" in bad.stderr
    _psql(pg, f"UPDATE builder.ai_calls SET workflow_proposal_id = '{WP}'")
    bad = _psql(pg, "UPDATE builder.ai_calls SET workflow_proposal_id = NULL", check=False)
    assert bad.returncode != 0 and "immutable" in bad.stderr
    before = _digest(pg, "builder")
    fks_before = _q(pg, EXTERNAL_FK_COUNT)
    assert int(fks_before) == 7  # 5 owners -> core.users, mapping -> orch.workflows, usage -> ai

    # Content is immutable; status may change; published ids are set once.
    bad = _psql(pg, f"UPDATE builder.workflow_proposals SET definition = '{{}}' WHERE id = '{WP}'",
                check=False)  # fmt: skip
    assert bad.returncode != 0 and "immutable" in bad.stderr
    bad = _psql(pg, f"UPDATE builder.plugin_proposals SET spec = '{{}}' WHERE id = '{PP}'",
                check=False)  # fmt: skip
    assert bad.returncode != 0 and "immutable" in bad.stderr
    _psql(pg, f"UPDATE builder.workflow_proposals SET status = 'submitted' WHERE id = '{WP}'")
    _psql(pg, f"UPDATE builder.workflow_proposals SET status = 'valid' WHERE id = '{WP}'")
    assert _digest(pg, "builder") == before

    # The two Phase 4 policies require a different approver with fresh re-authentication.
    rows = _q(pg, "SELECT kind_pattern, required_approvals, allow_self_approval, require_reauth "
                  "FROM audit.approval_policies WHERE description LIKE '%[phase4:0051]' "
                  "ORDER BY kind_pattern")  # fmt: skip
    assert rows.splitlines() == ["builder.workflow|1|f|t"]  # plugin.version untouched

    # Budget CHECK accepts 'builder' only at 0051.
    assert "builder" in _q(pg, "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                               "WHERE conname = 'ck_usage_budget'")  # fmt: skip

    # 1. Downgrade keeps every builder row in the private keep schema.
    down = _alembic(scratch, "downgrade", "0050")
    assert down.returncode == 0, down.stderr[-3000:]
    assert _q(pg, "SELECT count(*) FROM pg_namespace WHERE nspname = 'builder'") == "0"
    assert _digest(pg, KEEP, "builder_") == before
    assert _q(pg, f"SELECT has_schema_privilege('public', '{KEEP}', 'USAGE')") == "f"
    assert _q(pg, "SELECT count(*) FROM audit.approval_policies "
                  "WHERE description LIKE '%[phase4:0051]'") == "0"  # fmt: skip
    assert "builder" not in _q(pg, "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                                   "WHERE conname = 'ck_usage_budget'")  # fmt: skip
    # Kept tables pin nothing outside the keep (Phase 3 convention), so a further downgrade
    # can still drop orch/core/ai tables; the keys leaving `builder` are recorded instead.
    assert _q(pg, f"SELECT count(*) FROM {KEEP}.builder_external_fks") == fks_before
    assert _q(pg, EXTERNAL_FK_COUNT.replace("'builder'", f"'{KEEP}'")) == "0"

    # 2. Re-upgrade restores the same rows, triggers included, and removes the keep schema.
    up = _alembic(scratch, "upgrade", "0051")
    assert up.returncode == 0, up.stderr[-3000:]
    assert _digest(pg, "builder") == before
    assert _q(pg, f"SELECT count(*) FROM pg_namespace WHERE nspname = '{KEEP}'") == "0"
    assert _q(pg, EXTERNAL_FK_COUNT) == fks_before  # re-added ...
    assert _q(pg, EXTERNAL_FK_COUNT + " AND NOT c.convalidated") == "0"  # ... and validated
    bad = _psql(pg, f"UPDATE builder.workflow_proposals SET definition = '{{}}' WHERE id = '{WP}'",
                check=False)  # fmt: skip
    assert bad.returncode != 0 and "immutable" in bad.stderr


def test_0051_on_an_empty_database_drops_cleanly(scratch: str) -> None:
    pg = scratch.replace("+asyncpg", "")
    assert _alembic(scratch, "upgrade", "0051").returncode == 0
    assert _alembic(scratch, "downgrade", "0050").returncode == 0
    assert _q(pg, "SELECT count(*) FROM pg_namespace WHERE nspname IN ('builder', "
                  f"'{KEEP}')") == "0"  # fmt: skip
    assert _alembic(scratch, "upgrade", "0051").returncode == 0
    assert _q(pg, "SELECT count(*) FROM information_schema.tables "
                  "WHERE table_schema = 'builder'") == "6"  # fmt: skip


# Grants with production-style roles: tests/test_db_roles.py::test_app_role_builder_grants.
