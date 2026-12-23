"""Regression tests for the Phase 2 runtime review findings that need no database: the orch
mapping of an unexpected plugin-step exception, redaction gaps (URL credentials, credential
key words, U+0000), Phase 2 eligibility (builtin trust and creation method only)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.orchestrator import task_runner
from app.orchestrator import tasks as rules
from app.plugins import redact
from app.plugins.contract import PermissionContext
from app.plugins.registry import check_eligible

# --- 1c. an exception from run_plugin_step is final -------------------------------------------


async def test_unexpected_plugin_step_exception_is_a_final_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(task_runner, "run_plugin_step", boom)
    claim: Any = SimpleNamespace(agent_id=task_runner.task_store.PLUGIN_AGENT_ID)
    sm: Any = object()
    out = await task_runner.run_action(claim, freefall=None, sm=sm, settings=None)
    assert not out.ok and out.error_code == "plugin_internal_error"
    assert out.error_code not in rules.TRANSIENT


# --- 4. redaction gaps ------------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["preview", "data"])
def test_url_credentials_are_redacted_in_both_profiles(profile: Any) -> None:
    text = "connect to postgresql://app:hunter2pass@db.internal:5432/main now"
    out = redact.redact_text(text, profile)
    assert "hunter2pass" not in out and "app:" not in out
    assert "postgresql://" in out and "@db.internal:5432/main" in out
    value = redact.redact({"note": "https://u:p4ssw0rd@example.com/x"}, profile=profile)
    assert value == {"note": "https://[REDACTED]@example.com/x"}


@pytest.mark.parametrize(
    "key",
    ["pwd", "db_pass", "passwd", "passcode", "dsn", "connection_string", "connectionString",
     "private_key", "credential", "credentials"],
)  # fmt: skip
def test_preview_redacts_more_credential_keys(key: str) -> None:
    assert redact.redact({key: "value-1234"}) == {key: redact.REDACTED}


@pytest.mark.parametrize(
    "key",
    ["pwd", "passwd", "passcode", "dsn", "connection_string", "private_key", "credentials"],
)
def test_data_profile_redacts_credential_keys(key: str) -> None:
    assert redact.redact({key: "value-1234"}, profile="data") == {key: redact.REDACTED}


def test_data_profile_keeps_ordinary_keys() -> None:
    value = {"passed": True, "pass_count": 3, "compass": "n", "sha256": "ab" * 32}
    assert redact.redact(value, profile="data") == value


def test_nul_helpers_and_previews() -> None:
    v = {"a\x00": ["x\x00y", 1]}
    assert redact.has_nul(v) and not redact.has_nul({"a": ["b"]})
    assert redact.scrub_nul(v) == {"a\ufffd": ["x\ufffdy", 1]}
    assert not redact.has_nul(redact.bounded_preview(v, 4096))
    assert "\x00" not in redact.redact_text("a\x00b")


# --- 8. Phase 2 executes builtin code only ----------------------------------------------------


def _row(**kw: Any) -> Any:
    base = dict(
        lifecycle="active",
        execution_mode="inproc",
        permissions=[],
        approval_required=False,
        trust="builtin",
        creation_method="builtin",
    )
    return SimpleNamespace(**{**base, **kw})


def test_only_builtin_trust_and_creation_method_are_eligible() -> None:
    perm = PermissionContext()
    assert check_eligible(_row(), perm) == []
    assert check_eligible(_row(trust="reviewed"), perm) == ["trust_not_builtin"]
    assert check_eligible(_row(creation_method="imported"), perm) == ["creation_method_not_builtin"]
    assert check_eligible(_row(trust="reviewed", creation_method="ai_generated"), perm) == [
        "trust_not_builtin",
        "creation_method_not_builtin",
    ]


# --- 3. library messages never carry exception text or cell values ----------------------------


def _lib_run(pid: str, inp: dict[str, Any], cfg: dict[str, Any]) -> Any:
    import uuid

    from app.plugins.contract import PluginContext
    from app.plugins.library import builtin_plugins

    spec = next(s for s in builtin_plugins() if s.plugin_id == pid)
    assert spec.handler is not None
    ctx = PluginContext(
        execution_id=uuid.UUID(int=1), correlation_id=uuid.UUID(int=2), plugin_ref=spec.ref
    )
    return spec.handler(
        ctx, spec.input_model.model_validate(inp), spec.config_model.model_validate(cfg)
    )


def test_timestamp_failures_do_not_echo_the_cell_value() -> None:
    from app.plugins.contract import PluginError

    table = {"columns": [{"name": "t"}], "rows": [{"t": "acct-SECRETVALUE-42"}]}
    cfg = {"columns": ["t"], "format": "%Y-%m-%d"}
    with pytest.raises(PluginError) as e:
        _lib_run("data.datetime.normalize", {"table": table}, cfg)
    assert e.value.code == "bad_timestamp" and "SECRETVALUE" not in e.value.message
    assert "row 0" in e.value.message and "column t" in e.value.message
    out = _lib_run("data.datetime.normalize", {"table": table}, {**cfg, "on_error": "null"})
    dumped = out.model_dump_json()
    assert "SECRETVALUE" not in dumped and "unreadable timestamp" in dumped


def test_strategy_and_spec_errors_use_fixed_reasons() -> None:
    import inspect

    from app.plugins.adapters import research

    src = inspect.getsource(research)
    assert "str(exc)" not in src and "{exc}" not in src


# --- 11d. response Literals mirror the contract enums / CHECK constraints ---------------------


def test_response_literals_match_the_contract() -> None:
    from typing import get_args

    from app.models.orch import STEP_STATUS_SQL, TASK_STATUS_SQL
    from app.models.plugins import EXEC_STATUS_SQL
    from app.plugins import contract as c
    from app.schemas import plugins as sch

    def sql(v: str) -> set[str]:
        return {x.strip().strip("'") for x in v.split(",")}

    pairs = [
        (sch.LifecycleLit, {e.value for e in c.Lifecycle}),
        (sch.SideEffectLit, {e.value for e in c.SideEffect}),
        (sch.DeterminismLit, {e.value for e in c.Determinism}),
        (sch.ExecutionModeLit, {e.value for e in c.ExecutionMode}),
        (sch.TrustLit, {e.value for e in c.Trust}),
        (sch.CreationMethodLit, {e.value for e in c.CreationMethod}),
        (sch.ExecutionStatusLit, sql(EXEC_STATUS_SQL)),
        (sch.RunStatusLit, sql(TASK_STATUS_SQL)),
        (sch.StepStatusLit, sql(STEP_STATUS_SQL)),
    ]
    for lit, values in pairs:
        assert set(get_args(lit)) == values, lit


def test_strip_abs_paths() -> None:
    assert redact.strip_abs_paths(
        {"t": ["/srv/a/tests/x.py::n", "tests/y.py", "https://h/a/b", r"C:\u\z.py"]}
    ) == {"t": ["x.py::n", "tests/y.py", "https://h/a/b", "z.py"]}
