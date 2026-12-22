"""Pure rules of the Phase 2 plugin runtime: redaction, discovery ranking and schema
compatibility, catalogue duplicates, eligibility, ref parsing, error-code mapping, workflow
definitions. No database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.orchestrator import tasks as rules
from app.orchestrator.task_runner import orch_code, plugin_outcome
from app.plugins import discovery, redact
from app.plugins.catalogue import Catalogue, DuplicatePluginVersion
from app.plugins.contract import ErrorClass, ExecutionResult, PermissionContext
from app.plugins.executor import parse_exec_ref
from app.plugins.registry import (
    RegistryError,
    check_eligible,
    latest_active,
    parse_ref,
    semver_key,
)
from app.plugins.workflows import WorkflowDefinition
from tests import test_plugins_kit as kit

# --- redaction --------------------------------------------------------------------------------


def test_preview_redacts_keys_and_values_case_insensitively() -> None:
    value = {
        "Password": "hunter2",
        "API_KEY": "x",
        "accessToken": "y",
        "Authorization": "Bearer abc",
        "cookie": "c",
        "nested": {"client_secret": "s", "list": [{"refresh_token": "r"}]},
        "note": f"call with {kit.SECRET} and Bearer eyJabc.def.ghi please",
        "hash": "a" * 64,
        "token_count": 12,
        "max_tokens": 100,
        "title": "fine",
    }
    out = redact.redact(value)
    flat = redact.canonical_json(out)
    for leaked in ("hunter2", kit.SECRET, "Bearer abc", '"r"', '"s"', "a" * 64):
        assert leaked not in flat
    assert out["token_count"] == 12 and out["max_tokens"] == 100 and out["title"] == "fine"


def test_data_profile_keeps_digests_and_plain_keys() -> None:
    value = {"key": "group-a", "sha": "f" * 64, "password": "p", "msg": f"x {kit.SECRET}"}
    out = redact.redact(value, profile="data")
    assert out["key"] == "group-a" and out["sha"] == "f" * 64
    assert out["password"] == redact.REDACTED and kit.SECRET not in out["msg"]


def test_preview_is_bounded_in_depth_items_and_bytes() -> None:
    deep: dict[str, Any] = {}
    cur = deep
    for _ in range(20):
        cur["n"] = {}
        cur = cur["n"]
    assert "[…]" in str(redact.redact(deep))
    big = {"items": list(range(10_000)), "text": "z" * 100_000}
    prev = redact.bounded_preview(big, 1024)
    assert redact.json_bytes(prev) <= 1024


def test_redaction_never_mutates_its_input() -> None:
    v = {"password": "p", "l": [1, 2]}
    redact.redact(v)
    assert v == {"password": "p", "l": [1, 2]}


# --- catalogue, refs, versions ----------------------------------------------------------------


def test_duplicate_versions_in_one_catalogue_are_refused() -> None:
    with pytest.raises(DuplicatePluginVersion):
        Catalogue([kit.UPPER, kit.COUNT, kit.UPPER])
    cat = Catalogue([kit.UPPER, kit.UPPER_V2])  # same id, two versions: fine
    assert cat.get("test.text.upper", "1.1.0") is kit.UPPER_V2


@pytest.mark.parametrize("bad", ["x", "a.b", "a.b@1", "a.b@latest", "a.b@^1.0.0", "a.b@1.0"])
def test_plugin_refs_pin_an_exact_semver(bad: str) -> None:
    with pytest.raises(RegistryError):
        parse_ref(bad)
    assert parse_ref("a.b@1.2.3") == ("a.b", "1.2.3")


def test_semver_order_and_latest_active_is_display_only() -> None:
    assert sorted(["1.10.0", "1.2.0", "2.0.0", "1.2.10"], key=semver_key) == [
        "1.2.0", "1.2.10", "1.10.0", "2.0.0"
    ]  # fmt: skip
    rows: Any = [
        SimpleNamespace(version="1.0.0", lifecycle="active"),
        SimpleNamespace(version="1.2.0", lifecycle="deprecated"),
        SimpleNamespace(version="1.1.0", lifecycle="active"),
    ]
    assert latest_active(rows) == "1.1.0"


@pytest.mark.parametrize(
    "ref",
    ["/etc/passwd", "https://x.test/a", "exec:not-a-uuid", "exec:", "step:1", "exec:" + "0" * 36,
     f"exec:{uuid.uuid4()}.a..b", f"exec:{uuid.uuid4()}./x"],
)  # fmt: skip
def test_malformed_execution_refs_are_refused(ref: str) -> None:
    with pytest.raises(Exception) as err:
        parse_exec_ref(ref)
    assert getattr(err.value, "code", "") == "malformed_ref"


def test_execution_ref_with_path() -> None:
    eid = uuid.uuid4()
    assert parse_exec_ref(f"exec:{eid}.rows.0.name") == (eid, ["rows", "0", "name"])


# --- eligibility ------------------------------------------------------------------------------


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


def test_eligibility_reasons() -> None:
    perm = PermissionContext(scopes=frozenset({"agents:read"}))
    assert check_eligible(_row(), perm) == []
    assert check_eligible(_row(lifecycle="deprecated"), perm) == []
    assert check_eligible(_row(lifecycle="revoked"), perm) == ["lifecycle_revoked"]
    assert check_eligible(_row(lifecycle="draft"), perm) == ["lifecycle_draft"]
    assert check_eligible(_row(execution_mode="sandbox"), perm) == ["execution_mode_unavailable"]
    assert check_eligible(_row(permissions=["freefall:read"]), perm) == ["permission_denied"]
    assert check_eligible(_row(approval_required=True), perm) == ["approval_required"]
    assert check_eligible(_row(trust="untrusted"), perm) == ["untrusted"]


# --- orch mapping -----------------------------------------------------------------------------


def _result(**kw: Any) -> ExecutionResult:
    now = datetime.now(UTC)
    base: dict[str, Any] = dict(
        execution_id=uuid.uuid4(), status="failed", started_at=now, finished_at=now, duration_ms=1
    )
    return ExecutionResult(**{**base, **kw})


def test_error_classes_map_onto_orch_retry_rules() -> None:
    t = _result(status="timed_out", error_class=ErrorClass.timeout, retry_eligible=True)
    assert orch_code(t) == ("timeout", True)
    i = _result(error_class=ErrorClass.internal_error, retry_eligible=True)
    assert orch_code(i) == ("upstream_error", False)
    t2 = _result(status="timed_out", error_class=ErrorClass.timeout, retry_eligible=False)
    assert orch_code(t2) == ("plugin_timeout", False)
    v = _result(status="refused", error_class=ErrorClass.invalid_input)
    assert orch_code(v) == ("plugin_invalid_input", False)
    # The codes drive tasks.should_retry exactly as for other agents.
    assert rules.should_retry(
        idempotent=True, error_code="upstream_error", attempts_started=1, max_attempts=2
    )
    assert not rules.should_retry(
        idempotent=True, error_code="plugin_invalid_input", attempts_started=1, max_attempts=5
    )


def test_step_summary_fits_the_orch_output_cap() -> None:
    r = _result(status="succeeded", output={"x": "y" * 100_000, "n": list(range(5000))})
    out = plugin_outcome(r, summary_bytes=4096).output
    assert out is not None and redact.json_bytes(out) < 8192
    assert out["execution_id"] == str(r.execution_id)


# --- discovery --------------------------------------------------------------------------------


def _cand(pid: str, spec: Any, *, reuse: int = 0, lifecycle: str = "active") -> Any:
    return discovery.Candidate(
        plugin_id=pid,
        version=spec.version,
        name=spec.name,
        category=spec.category.value,
        capabilities=tuple(sorted(spec.capabilities)),
        lifecycle=lifecycle,
        permissions=tuple(sorted(spec.security.permissions)),
        side_effect=spec.side_effect.value,
        determinism=spec.determinism.value,
        input_schema=spec.input_model.model_json_schema(),
        output_schema=spec.output_model.model_json_schema(),
        reuse=reuse,
    )


def test_capability_prefix_matches_on_dot_boundaries_only() -> None:
    assert discovery.capability_match(["text.stats"], "text") == (True, False)
    assert discovery.capability_match(["text.stats"], "text.stats") == (True, True)
    assert discovery.capability_match(["textual.x"], "text") == (False, False)


def test_schema_compatibility_rules() -> None:
    upper_out = kit.UpperOut.model_json_schema()
    # count needs `text: str`; upper produces `text: str` -> compatible
    assert discovery.compatibility(kit.TextIn.model_json_schema(), upper_out) == (2, ("text",))
    # sum needs `values: list[float]`; upper has none -> incompatible
    assert discovery.compatibility(kit.ValuesIn.model_json_schema(), upper_out) is None
    # integer satisfies number, not the other way round
    num_in = {"properties": {"n": {"type": "number"}}, "required": ["n"]}
    int_in = {"properties": {"n": {"type": "integer"}}, "required": ["n"]}
    int_out = {"properties": {"n": {"type": "integer"}}}
    num_out = {"properties": {"n": {"type": "number"}}}
    assert discovery.compatibility(num_in, int_out) is not None
    assert discovery.compatibility(int_in, num_out) is None
    # Optional producer field (null) cannot feed a required non-null input
    opt_out = {"properties": {"n": {"anyOf": [{"type": "integer"}, {"type": "null"}]}}}
    assert discovery.compatibility(num_in, opt_out) is None
    # array item types are compared
    arr_in = {
        "properties": {"v": {"type": "array", "items": {"type": "number"}}},
        "required": ["v"],
    }
    arr_str = {"properties": {"v": {"type": "array", "items": {"type": "string"}}}}
    assert discovery.compatibility(arr_in, arr_str) is None


def test_discovery_order_is_total_and_deterministic() -> None:
    cands = [
        _cand("b.count", kit.COUNT, reuse=1),
        _cand("a.count", kit.COUNT, reuse=1),
        _cand("c.count", kit.COUNT, reuse=9),
        _cand("z.upper", kit.UPPER, reuse=0),
        _cand("d.sum", kit.SUM, reuse=50),
        _cand("e.draft", kit.COUNT, reuse=99, lifecycle="draft"),
    ]
    q = discovery.Query(accepts=kit.UpperOut.model_json_schema())
    ids = [m.candidate.plugin_id for m in discovery.rank(cands, q)]
    assert ids == ["c.count", "a.count", "b.count", "z.upper"]  # draft and sum excluded
    for _ in range(5):  # stable under input order
        assert [m.candidate.plugin_id for m in discovery.rank(list(reversed(cands)), q)] == ids
    q2 = discovery.Query(capability="text")
    ranked = discovery.rank(cands, q2)
    assert all(not m.exact_capability for m in ranked)
    q3 = discovery.Query(capability="text.stats")
    first = discovery.rank([*cands, _cand("y.upper", kit.UPPER)], q3)
    assert first[0].exact_capability and first[0].candidate.plugin_id == "c.count"


def test_discovery_filters_permissions_and_side_effects() -> None:
    cands = [_cand("s.scoped", kit.ADMIN_ONLY), _cand("r.report", kit.REPORT)]
    none = discovery.rank(cands, discovery.Query(permissions=frozenset({"agents:read"})))
    assert [m.candidate.plugin_id for m in none] == ["r.report"]
    art = discovery.rank(cands, discovery.Query(side_effect="artifact"))
    assert [m.candidate.plugin_id for m in art] == ["r.report"]


# --- workflow definitions ---------------------------------------------------------------------


def test_workflow_definition_rejects_unknown_fields_and_duplicate_keys() -> None:
    step = {"key": "a", "plugin": "test.text.upper@1.0.0"}
    WorkflowDefinition.model_validate({"id": "wf.demo", "title": "t", "steps": [step]})
    with pytest.raises(ValidationError):
        WorkflowDefinition.model_validate({"id": "wf.demo", "title": "t", "steps": [step, step]})
    with pytest.raises(ValidationError):
        WorkflowDefinition.model_validate(
            {"id": "wf.demo", "title": "t", "steps": [step], "dag": {}}
        )
    with pytest.raises(ValidationError):
        WorkflowDefinition.model_validate({"id": "Bad Id", "title": "t", "steps": [step]})
