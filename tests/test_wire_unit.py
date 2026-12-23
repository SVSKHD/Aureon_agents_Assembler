"""Phase 3 integration wiring (docs/platform/phase3-notes/wire.md), pure parts: the shutdown
grace setting, the 0049 retention indexes in the models, the db_clean table list, the plan's
pins, the stop scope through check_eligible, and the dispatch gate's codes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.models.orch import OrchTask
from app.models.plugins import PluginExecution
from app.orchestrator import graph_store, policy_hooks
from app.plugins.contract import PermissionContext
from app.plugins.registry import RevocationStatus, check_eligible
from app.workers.orchestrator import _shutdown_grace
from app.workflows import compiler
from tests import conftest

BASE: dict[str, Any] = dict(
    ENV="test",
    DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/none",
    SECRET_KEY="t" * 40,
    CORS_ORIGINS="http://localhost:5173",
    GITHUB_TOKEN=None,
    DISCORD_WEBHOOK_URL=None,
    ANTHROPIC_API_KEY=None,
)


# --- 4. ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS ------------------------------------------------------


def test_shutdown_grace_default_and_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.delenv("ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS", raising=False)
    s = Settings(DATA_ROOT=tmp_path, **BASE)
    assert s.ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS == 20
    assert _shutdown_grace(s) == 20.0
    # the environment still configures it (tests/recovery_worker.py sets it to 1)
    monkeypatch.setenv("ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS", "1")
    s = Settings(DATA_ROOT=tmp_path, **BASE)
    assert _shutdown_grace(s) == 1.0
    assert _shutdown_grace(s.model_copy(update={"ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS": 0})) == 0.0


@pytest.mark.parametrize("bad", ["-1", "601", "soon"])
def test_shutdown_grace_is_validated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, bad: str
) -> None:
    monkeypatch.setenv("ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS", bad)
    with pytest.raises(ValidationError):
        Settings(DATA_ROOT=tmp_path, **BASE)


def test_worker_no_longer_reads_the_environment_directly() -> None:
    import inspect

    import app.workers.orchestrator as worker

    assert "os.environ" not in inspect.getsource(worker)


# --- 5. db_clean ---------------------------------------------------------------------------------


def test_db_clean_truncates_the_phase3_request_tables() -> None:
    tables = {t.strip(" ,") for t in conftest.DB_CLEAN_TRUNCATE.split()}
    assert "plugins.lifecycle_requests" in tables
    assert "orch.control_requests" in tables


# --- 6. the 0049 retention indexes in the models ------------------------------------------------


@pytest.mark.parametrize(
    ("table", "name", "where"),
    [
        (PluginExecution.__table__, "ix_plugin_executions_finished", "finished_at IS NOT NULL"),
        (
            OrchTask.__table__,
            "ix_orch_tasks_finished",
            "status IN ('succeeded','failed','cancelled')",
        ),
    ],
)
def test_retention_indexes_mirror_0049(table: Any, name: str, where: str) -> None:
    ix = {i.name: i for i in table.indexes}[name]
    assert [c.name for c in ix.columns] == ["finished_at"]
    assert str(ix.dialect_options["postgresql"]["where"]) == where


# --- 1. plan pins ---------------------------------------------------------------------------


def _info(**kw: Any) -> compiler.PluginInfo:
    base: dict[str, Any] = dict(
        plugin_id="test.p",
        version="1.0.0",
        checksum="c" * 64,
        lifecycle="active",
        approval_required=False,
        execution_mode="inproc",
        ai_usage="none",
        idempotent=True,
        side_effect="none",
        timeout_seconds=30,
        input_schema={},
        output_schema={},
        closure_checksum="d" * 64,
    )
    return compiler.PluginInfo(**{**base, **kw})


def test_plan_pins_artifact_only_for_bundles() -> None:
    assert compiler._pin(_info()) == {"checksum": "c" * 64, "closure_checksum": "d" * 64}
    pin = compiler._pin(
        _info(execution_mode="sandbox", closure_checksum=None, artifact_sha256="e" * 64)
    )
    assert pin == {"checksum": "c" * 64, "closure_checksum": None, "artifact_sha256": "e" * 64}


def test_plan_of_builtins_is_unchanged_by_the_artifact_pin() -> None:
    defn = {
        "schema_version": 2,
        "id": "t.pins",
        "title": "pins",
        "steps": [{"key": "a", "plugin": "test.p@1.0.0"}],
    }
    one = compiler.compile_workflow(defn, {"test.p@1.0.0": _info()})
    two = compiler.compile_workflow(defn, {"test.p@1.0.0": _info()})
    assert one.plan["plugins"] == {
        "test.p@1.0.0": {"checksum": "c" * 64, "closure_checksum": "d" * 64}
    }
    assert one.plan_sha256 == two.plan_sha256


# --- 2. stop scope through check_eligible ----------------------------------------------------


def _stop_row(**kw: Any) -> Any:
    base = dict(
        plugin_id="test.stop",
        version="1.0.0",
        lifecycle="active",
        execution_mode="inproc",
        permissions=[],
        approval_required=False,
        trust="builtin",
        creation_method="builtin",
        side_effect="stop",
    )
    return SimpleNamespace(**{**base, **kw})


def test_check_eligible_takes_the_stop_scope() -> None:
    import uuid

    perm = PermissionContext(user_id=uuid.uuid4())
    assert check_eligible(_stop_row(), perm) == ["stop_target_out_of_scope"]
    assert check_eligible(_stop_row(), perm, stop_target_in_scope=False) == [
        "stop_target_out_of_scope"
    ]
    assert check_eligible(_stop_row(), perm, stop_target_in_scope=True) == []
    # not a stop: the flag changes nothing
    assert check_eligible(_stop_row(side_effect="none"), perm, stop_target_in_scope=False) == []


# --- 3. revocation --------------------------------------------------------------------------


def test_dispatch_gate_codes_and_skip_reason() -> None:
    assert policy_hooks.GATE_CODES == ("plugin_revoked", "stop_target_out_of_scope")
    assert policy_hooks.DispatchGate(()).allowed
    assert not policy_hooks.DispatchGate(("plugin_revoked",)).allowed
    assert graph_store.SKIP_UPSTREAM_REVOKED == "upstream_revoked"
    # the orch step column holds it
    assert len(graph_store.SKIP_UPSTREAM_REVOKED) <= 32


@pytest.mark.parametrize(
    ("category", "isolation", "action"),
    [
        ("security", "runc_hardened", "cancel_at_heartbeat"),
        ("security", "runsc", "cancel_at_heartbeat"),
        ("security", "inproc", "finish_flagged"),
        ("security", None, "finish_flagged"),
        ("defect", "runsc", "finish_flagged"),
    ],
)
def test_running_action_contract(category: str, isolation: str | None, action: str) -> None:
    st = RevocationStatus("p@1.0.0", True, category)
    assert st.running_action(isolation) == action
    assert st.dependents_refused
    assert RevocationStatus("p@1.0.0", False).running_action(isolation) == "none"
