"""F-2: a rollback below the Phase 3 migrations (0049 -> 0044) and a re-upgrade keep the
Phase 3 data of a populated database: graph workflow definitions with their compiled plans
(immutable rows), graph run and step metadata, plugin version definition columns, execution
resource records, the side-effect ledger, artifacts and the control / lifecycle audit rows.

Rows that changed while the database was downgraded are not restored over the newer state:
they stay in the private schema `aureon_rollback_kept` for an operator. A downgrade refuses
while a graph run is unfinished. Runs on a scratch database of the test cluster."""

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

U = "00000000-0000-4000-8000-0000000000a1"
T_KEPT = "00000000-0000-4000-8000-0000000000b1"  # finished graph run, untouched while down
T_CHANGED = "00000000-0000-4000-8000-0000000000b2"  # finished graph run, changed while down
T_DELETED = "00000000-0000-4000-8000-0000000000b3"  # deleted while down
T_LIVE = "00000000-0000-4000-8000-0000000000b4"  # unfinished graph run: blocks the downgrade
S_A = "00000000-0000-4000-8000-0000000000c1"
S_B = "00000000-0000-4000-8000-0000000000c2"
S_C = "00000000-0000-4000-8000-0000000000c3"
E_1 = "00000000-0000-4000-8000-0000000000d1"
PLAN_V2 = '{"steps": [{"key": "a"}, {"key": "b", "depends_on": ["a"]}], "plugins": {}}'
PLAN_V3 = '{"steps": [{"key": "only"}], "plugins": {}}'


def _psql(url: str, sql: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", url, "-c", sql],
        capture_output=True, text=True, check=check,
    )  # fmt: skip


def _q(url: str, sql: str) -> str:
    return _psql(url, sql).stdout.strip()


def _head() -> str:
    """The migration head of this tree (later migrations, e.g. Places 0050, follow 0049)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_heads()
    assert len(heads) == 1, heads
    return heads[0]


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url, "MIGRATIONS_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=600,
    )  # fmt: skip


def _task(tid: str, status: str, *, engine: str = "graph") -> str:
    return (
        "INSERT INTO orch.tasks (id, owner_user_id, created_by, title, trigger, idempotency_key, "
        "request_digest, status, engine, max_parallel, python_only, plan_sha256, budget, "
        "cancel_reason, updated_at) VALUES "
        f"('{tid}', '{U}', '{U}', 'f2', 'now', 'k-{tid}', repeat('0', 64), '{status}', "
        f"'{engine}', 3, true, repeat('a', 64), '{{\"max_steps\": 9}}', "
        f"{'NULL' if status != 'cancelled' else "'cancelled_by_user'"}, "
        "'2026-12-20T10:00:00Z');"
    )


def _step(sid: str, tid: str, key: str, status: str, *, deps: str = "{}", attempts: int = 1) -> str:
    return (
        "INSERT INTO orch.task_steps (id, task_id, ordinal, name, agent_id, action, idempotent, "
        "approval_required, timeout_seconds, status, max_attempts, step_key, depends_on, "
        "trigger_rule, fence, checkpoint, input_digest) VALUES "
        f"('{sid}', '{tid}', {ord(key[0])}, '{key}', 'plugin', 'run', true, false, 60, "
        f"'{status}', {attempts}, '{key}', '{deps}', 'none_failed', 4, "
        f"'{{\"cursor\": 2}}', repeat('e', 64));"
    )


SEED = f"""
INSERT INTO core.users (id, email, password_hash, role_id)
  VALUES ('{U}', 'f2-rollback@example.invalid', 'x', (SELECT min(id) FROM core.roles));
INSERT INTO orch.workflows (id, title, created_by) VALUES ('wf.f2', 'f2', 'test');
INSERT INTO orch.workflow_versions
  (workflow_id, version, definition, sha256, created_by, schema_version, plan, plan_sha256)
VALUES
  ('wf.f2', 1, '{{"id": "wf.f2", "steps": []}}', repeat('1', 64), 'test', 1, NULL, NULL),
  ('wf.f2', 2, '{{"id": "wf.f2", "schema_version": 2}}', repeat('2', 64), 'test', 2,
   '{PLAN_V2}', repeat('b', 64)),
  ('wf.f2', 3, '{{"id": "wf.f2", "schema_version": 2}}', repeat('3', 64), 'test', 2,
   '{PLAN_V3}', repeat('c', 64));
{_task(T_KEPT, "failed")}
{_task(T_CHANGED, "cancelled")}
{_task(T_DELETED, "succeeded")}
{_task(T_LIVE, "running")}
{_step(S_A, T_KEPT, "a", "succeeded")}
{_step(S_B, T_KEPT, "b", "uncertain", deps="{a}", attempts=8)}
{_step(S_C, T_CHANGED, "c", "cancelled")}
INSERT INTO plugins.plugins (id, name, description, category, capabilities, author,
  creation_method) VALUES ('test.f2', 'f2', 'f2', 'control', '{{}}', 'test', 'builtin');
INSERT INTO plugins.plugin_versions (plugin_id, version, checksum, input_schema, output_schema,
  config_schema, determinism, idempotent, retry_eligible, side_effect, execution_mode,
  timeout_seconds, limits, network, filesystem, approval_required, trust, creation_method,
  source_ref, ai_usage, lifecycle, closure_checksum, sandbox_image, policy)
VALUES ('test.f2', '1.0.0', repeat('f', 64), '{{}}', '{{}}', '{{}}', 'deterministic', true,
  true, 'stop', 'inproc', 30, '{{}}', 'none', 'none', false, 'builtin', 'builtin', 'test',
  'none', 'pending_approval', repeat('9', 64), 'aureon-sandbox:dev', '{{"cpu": 1}}');
INSERT INTO plugins.executions (id, correlation_id, plugin_id, plugin_version, idempotency_key,
  input_digest, status, finished_at, run_id, isolation, worker_id, cpu_ms, resource_source,
  policy_violations)
VALUES ('{E_1}', gen_random_uuid(), 'test.f2', '1.0.0', 'exec-f2', repeat('0', 64),
  'cancelled', '2026-12-20T10:00:00Z', '{T_KEPT}', 'inproc', 'w-f2', 5, 'rusage',
  '["violation_channel:tampered"]');
INSERT INTO orch.side_effects (idempotency_key, task_id, kind, status, target)
  VALUES ('se-f2-1', '{T_KEPT}', 'stop', 'committed', 'x'),
         ('se-f2-2', '{T_DELETED}', 'stop', 'uncertain', 'y');
INSERT INTO plugins.artifacts (sha256, content, size_bytes, created_by)
  VALUES (repeat('7', 64), '\\x0102', 2, 'test');
INSERT INTO orch.control_requests (user_id, idempotency_key, task_id, action, request_digest)
  VALUES ('{U}', 'ctl-f2-1', '{T_KEPT}', 'pause', repeat('d', 64)),
         ('{U}', 'ctl-f2-2', '{T_DELETED}', 'cancel', repeat('d', 64));
INSERT INTO plugins.lifecycle_requests (actor_user_id, idempotency_key, operation, plugin_id,
  version, request_digest, result)
  VALUES ('{U}', 'life-f2-1', 'validate', 'test.f2', '1.0.0', repeat('d', 64), '{{"ok": true}}');
"""


@pytest.fixture
def scratch() -> str:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    server = TEST_DATABASE_URL.replace("+asyncpg", "").rsplit("/", 1)[0]
    name = f"aureon_f2_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    _psql(f"{server}/postgres", f'CREATE DATABASE "{name}"')
    try:
        yield TEST_DATABASE_URL.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _psql(f"{server}/postgres", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_rollback_and_reupgrade_keep_phase3_data(scratch: str) -> None:
    url = scratch
    pg = url.replace("+asyncpg", "")
    up = _alembic(url, "upgrade", "head")
    assert up.returncode == 0, up.stderr[-3000:]
    _psql(pg, SEED)

    # 1. An unfinished graph run blocks the downgrade below 0045.
    refused = _alembic(url, "downgrade", "0044")
    assert refused.returncode != 0
    assert "graph run(s) are unfinished" in refused.stderr
    has_plan = (
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'orch' "
        "AND table_name = 'workflow_versions' AND column_name = 'plan'"
    )
    assert _q(pg, has_plan) == "1"
    _psql(pg, f"UPDATE orch.tasks SET status = 'succeeded' WHERE id = '{T_LIVE}'")

    # 2. Downgrade to Phase 2: the Phase 3 columns and tables are gone, their data is kept.
    down = _alembic(url, "downgrade", "0044")
    assert down.returncode == 0, down.stderr[-3000:]
    assert _q(pg, "SELECT version_num FROM public.aureon_alembic_version") == "0044"
    assert _q(pg, "SELECT to_regclass('orch.side_effects') IS NULL") == "t"
    kept = dict(
        line.split("|")
        for line in _q(
            pg,
            "SELECT c.relname, c.reltuples FROM pg_class c JOIN pg_namespace n "
            f"ON n.oid = c.relnamespace WHERE n.nspname = '{KEEP}' AND c.relkind = 'r'",
        ).splitlines()
    )
    assert set(kept) == {
        "orch_workflow_versions", "orch_tasks", "orch_task_steps", "plugins_plugin_versions",
        "plugins_executions", "orch_side_effects", "plugins_artifacts", "orch_control_requests",
        "plugins_lifecycle_requests",
    }  # fmt: skip
    # the kept schema is not reachable by other roles
    assert _q(pg, f"SELECT has_schema_privilege('public', '{KEEP}', 'USAGE')") == "f"

    # 3. Phase 2 activity while downgraded.
    _psql(pg, f"UPDATE orch.tasks SET updated_at = now() WHERE id = '{T_CHANGED}'")
    _psql(pg, f"DELETE FROM orch.tasks WHERE id = '{T_DELETED}'")
    _psql(pg, "INSERT INTO orch.workflow_versions (workflow_id, version, definition, sha256, "
              "created_by) VALUES ('wf.f2', 4, '{}', repeat('4', 64), 'phase2')")  # fmt: skip

    # 4. Re-upgrade: unchanged data comes back exactly.
    again = _alembic(url, "upgrade", "head")
    assert again.returncode == 0, again.stderr[-3000:]
    assert "were not restored; they stay there for review" in again.stderr

    wv = _q(pg, "SELECT version, schema_version, plan::text, coalesce(plan_sha256, '-') "
                "FROM orch.workflow_versions ORDER BY version").splitlines()  # fmt: skip
    assert wv[0] == "1|1||-"
    assert wv[1].split("|")[:2] == ["2", "2"] and wv[1].endswith("|" + "b" * 64)
    assert wv[2].split("|")[:2] == ["3", "2"] and wv[2].endswith("|" + "c" * 64)
    assert wv[3] == "4|1||-"  # written by Phase 2: stays a v1 definition
    assert _q(pg, "SELECT plan = %s::jsonb FROM orch.workflow_versions WHERE version = 2"
              % ("'" + PLAN_V2 + "'")) == "t"  # fmt: skip
    # the rows are immutable again
    blocked = _psql(pg, "UPDATE orch.workflow_versions SET plan = NULL WHERE version = 2",
                    check=False)  # fmt: skip
    assert blocked.returncode != 0 and "immutable" in blocked.stderr

    t = _q(pg, "SELECT engine, max_parallel, python_only, plan_sha256 = repeat('a', 64), "
               f"budget::text FROM orch.tasks WHERE id = '{T_KEPT}'")  # fmt: skip
    assert t == 'graph|3|t|t|{"max_steps": 9}'
    st = _q(pg, "SELECT step_key, status, max_attempts, depends_on::text, trigger_rule, fence, "
                f"checkpoint::text FROM orch.task_steps WHERE task_id = '{T_KEPT}' "
                "ORDER BY step_key").splitlines()  # fmt: skip
    assert st == [
        'a|succeeded|1|{}|none_failed|4|{"cursor": 2}',
        'b|uncertain|8|{a}|none_failed|4|{"cursor": 2}',
    ]
    # changed while downgraded: not overwritten, kept for review
    assert _q(pg, f"SELECT engine FROM orch.tasks WHERE id = '{T_CHANGED}'") == "sequential"
    assert _q(pg, f"SELECT count(*) FROM {KEEP}.orch_tasks") == "1"
    assert _q(pg, f"SELECT count(*) FROM {KEEP}.orch_task_steps") == "1"

    pv = _q(pg, "SELECT lifecycle, side_effect, closure_checksum = repeat('9', 64), "
                "sandbox_image, policy::text FROM plugins.plugin_versions "
                "WHERE plugin_id = 'test.f2'")  # fmt: skip
    assert pv == 'pending_approval|stop|t|aureon-sandbox:dev|{"cpu": 1}'
    ex = _q(pg, "SELECT status, isolation, worker_id, cpu_ms, resource_source, "
                f"policy_violations::text FROM plugins.executions WHERE id = '{E_1}'")  # fmt: skip
    assert ex == 'cancelled|inproc|w-f2|5|rusage|["violation_channel:tampered"]'

    se = _q(pg, "SELECT idempotency_key, coalesce(task_id::text, '-'), status "
                "FROM orch.side_effects ORDER BY id").splitlines()  # fmt: skip
    assert se == [f"se-f2-1|{T_KEPT}|committed", "se-f2-2|-|uncertain"]  # SET NULL semantics
    # the identity continues after the restored ids
    _psql(pg, "INSERT INTO orch.side_effects (idempotency_key, kind) VALUES ('se-f2-3', 'stop')")
    assert _q(pg, "SELECT count(DISTINCT id) FROM orch.side_effects") == "3"
    assert _q(pg, "SELECT encode(content, 'hex') FROM plugins.artifacts") == "0102"
    ctl = _q(pg, "SELECT idempotency_key FROM orch.control_requests ORDER BY id")
    assert ctl == "ctl-f2-1"  # the deleted run's request went with it (CASCADE semantics)
    assert _q(pg, "SELECT idempotency_key FROM plugins.lifecycle_requests") == "life-f2-1"
    assert _q(pg, "SELECT version_num FROM public.aureon_alembic_version") == _head()

    # 5. With leftovers still kept, another downgrade refuses rather than mixing them.
    blocked_down = _alembic(url, "downgrade", "0044")
    assert blocked_down.returncode != 0
    assert "still holds rows from an earlier downgrade" in blocked_down.stderr


def test_an_empty_database_leaves_no_kept_schema(scratch: str) -> None:
    pg = scratch.replace("+asyncpg", "")
    assert _alembic(scratch, "upgrade", "head").returncode == 0
    assert _alembic(scratch, "downgrade", "0044").returncode == 0
    assert _q(pg, f"SELECT count(*) FROM pg_namespace WHERE nspname = '{KEEP}'") == "0"
    assert _alembic(scratch, "upgrade", "head").returncode == 0
    assert _q(pg, f"SELECT count(*) FROM pg_namespace WHERE nspname = '{KEEP}'") == "0"
