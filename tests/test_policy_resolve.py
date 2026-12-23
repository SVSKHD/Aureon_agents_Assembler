"""Unit tests for the unified execution policy (app/runtime/policy.py) and the Phase 2
`check_eligible` wrapper. Pure: no database. Every refusal code of REFUSAL_ORDER is produced
at least once, and the policy fails closed on unknown values."""

from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from app.plugins import registry
from app.plugins.contract import PermissionContext
from app.runtime.policy import (
    REFUSAL_CODES,
    REFUSAL_ORDER,
    DefaultPolicySettings,
    Isolation,
    resolve_policy,
)

USER = uuid.uuid4()
PERM = PermissionContext(user_id=USER, scopes=frozenset({"plugins:execute", "files:read"}))
ON = DefaultPolicySettings(SANDBOX_ENABLED=True)
SEEN: set[str] = set()


def builtin(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "plugin_id": "x.builtin",
        "version": "1.0.0",
        "lifecycle": "active",
        "execution_mode": "inproc",
        "trust": "builtin",
        "creation_method": "builtin",
        "permissions": [],
        "approval_required": False,
        "side_effect": "none",
        "network": "none",
        "filesystem": "none",
        "secret_refs": [],
        "timeout_seconds": 30,
        "limits": {},
        "policy": {},
        "determinism": "deterministic",
        "ai_usage": "none",
        "idempotent": True,
        "retry_eligible": True,
        "artifact_sha256": None,
        "closure_checksum": "c" * 64,
        "approval_request_id": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def sandboxed(**kw: Any) -> SimpleNamespace:
    base = {
        "plugin_id": "x.imported",
        "execution_mode": "sandbox",
        "trust": "reviewed",
        "creation_method": "imported",
        "artifact_sha256": "a" * 64,
        "approval_request_id": uuid.uuid4(),
        "filesystem": "scratch",
    }
    base.update(kw)
    return builtin(**base)


def refuse(row: Any, **kw: Any) -> tuple[str, ...]:
    kw.setdefault("settings", ON)
    d = resolve_policy(row, kw.pop("permission", PERM), **kw)
    SEEN.update(c if not c.startswith("lifecycle_") else "lifecycle_*" for c in d.refusals)
    assert (d.policy is None) == bool(d.refusals)
    return d.refusals


def sandbox_ok(**kw: Any) -> dict[str, Any]:
    return {"available_isolation": Isolation.runsc, "integrity_ok": True, **kw}


# --- allowed paths ----------------------------------------------------------------------------


def test_builtin_inproc_allowed_with_clamped_limits() -> None:
    d = resolve_policy(builtin(limits={"memory_mb": 99_999}), PERM, settings=ON)
    assert d.allowed and d.policy is not None
    p = d.policy
    assert p.isolation_required is Isolation.inproc and p.memory_mb == ON.SANDBOX_MAX_MEMORY_MB
    assert p.retry_eligible and not p.stop_scope_required and p.secrets == frozenset()
    assert p.owner_user_id == USER and p.artifact_scope == "owner"
    assert len(p.digest()) == 64 and p.digest() == p.digest()


def test_sandbox_allowed_only_with_everything_verified() -> None:
    row = sandboxed(secret_refs=["REPORT_API_KEY"])
    d = resolve_policy(
        row, PERM, settings=ON, granted_secrets=frozenset({"REPORT_API_KEY"}), **sandbox_ok()
    )
    assert d.allowed and d.policy is not None
    assert d.policy.isolation_required is Isolation.runc_hardened
    assert d.policy.secrets == frozenset({"REPORT_API_KEY"})
    assert d.policy.artifact_sha256 == "a" * 64


def test_stop_compile_stage_defers_the_target() -> None:
    row = builtin(side_effect="stop", retry_eligible=True)
    d = resolve_policy(row, PERM, settings=ON, stage="compile")
    assert d.allowed and d.policy is not None
    assert d.policy.stop_scope_required and d.policy.retry_eligible is False
    ok = resolve_policy(row, PERM, settings=ON, stop_target_in_scope=True)
    assert ok.allowed


def test_worker_mode_only_for_the_worker() -> None:
    row = builtin(execution_mode="worker")
    assert refuse(row) == ("execution_mode_unavailable",)
    assert resolve_policy(row, PERM, settings=ON, worker_available=True).allowed
    # a non-builtin worker version never runs, even in the worker
    w = sandboxed(execution_mode="worker")
    assert "execution_mode_unavailable" in refuse(w, worker_available=True, **sandbox_ok())


# --- every refusal code -----------------------------------------------------------------------


def test_revoked_and_lifecycle() -> None:
    assert refuse(builtin(lifecycle="revoked")) == ("plugin_revoked",)
    assert refuse(builtin(lifecycle="draft")) == ("lifecycle_draft",)
    assert refuse(builtin(lifecycle="pending_approval")) == ("lifecycle_pending_approval",)
    assert refuse(builtin(lifecycle="deprecated")) == ()


def test_permissions_and_ownership() -> None:
    assert refuse(builtin(permissions=["admin:all"])) == ("permission_denied",)
    anon = PermissionContext(user_id=None, scopes=frozenset())
    for effect in ("internal_write", "external_write", "stop"):
        got = refuse(builtin(side_effect=effect), permission=anon, stop_target_in_scope=True)
        assert got == ("permission_denied",), effect
    assert refuse(builtin(side_effect="artifact"), permission=anon) == ()


def test_approvals() -> None:
    assert refuse(builtin(approval_required=True)) == ("approval_required",)
    assert refuse(builtin(approval_required=True), approved=True) == ()
    unapproved = sandboxed(approval_request_id=None)
    assert refuse(unapproved, **sandbox_ok()) == ("approval_required",)


def test_python_only() -> None:
    assert refuse(builtin(ai_usage="optional"), python_only=True) == ("python_only_ai_plugin",)
    assert refuse(builtin(ai_usage="optional")) == ()


def test_sandbox_required_and_isolation() -> None:
    # reviewed/untrusted code asking for in-process execution: never downgraded
    assert "sandbox_required" in refuse(sandboxed(execution_mode="inproc"), **sandbox_ok())
    assert refuse(sandboxed(), integrity_ok=True) == ("isolation_unavailable",)
    off = DefaultPolicySettings(SANDBOX_ENABLED=False)
    assert refuse(sandboxed(), settings=off, **sandbox_ok()) == ("isolation_unavailable",)
    weak = sandbox_ok(available_isolation=Isolation.runc_hardened)
    assert refuse(sandboxed(trust="untrusted"), **weak) == ("isolation_insufficient",)
    assert refuse(sandboxed(trust="reviewed"), **weak) == ()
    assert refuse(sandboxed(trust="untrusted"), **sandbox_ok()) == ()


def test_artifact_and_integrity() -> None:
    assert refuse(sandboxed(artifact_sha256=None), **sandbox_ok()) == ("artifact_missing",)
    assert refuse(sandboxed(), **sandbox_ok(integrity_ok=None)) == ("integrity_mismatch",)
    assert refuse(sandboxed(), **sandbox_ok(integrity_ok=False)) == ("integrity_mismatch",)
    # compile stage: the artifact is re-verified at dispatch, not now
    assert refuse(sandboxed(), **sandbox_ok(integrity_ok=None), stage="compile") == ()
    assert refuse(builtin(), integrity_ok=False) == ("integrity_mismatch",)
    assert refuse(builtin(), integrity_ok=None) == ()  # Phase 2 row, closure not recorded yet


def test_network() -> None:
    row = sandboxed(network="allowlist", policy={"network_hosts": ["api.example.com"]})
    assert refuse(row, **sandbox_ok()) == ("network_unavailable",)
    hosts_without_network = sandboxed(policy={"network_hosts": ["api.example.com"]})
    assert refuse(hosts_without_network, **sandbox_ok()) == ("policy_unknown_value",)
    bad_host = sandboxed(network="allowlist", policy={"network_hosts": ["*.evil"]})
    assert "policy_unknown_value" in refuse(bad_host, **sandbox_ok())


def test_filesystem() -> None:
    assert refuse(sandboxed(filesystem="read_data_root"), **sandbox_ok()) == ("filesystem_denied",)
    assert refuse(builtin(filesystem="scratch")) == ("filesystem_denied",)
    assert refuse(builtin(filesystem="read_data_root")) == ()


def test_secrets() -> None:
    row = sandboxed(secret_refs=["REPORT_API_KEY"])
    assert refuse(row, **sandbox_ok()) == ("secret_not_granted",)
    other = frozenset({"ANOTHER_KEY"})
    assert refuse(row, granted_secrets=other, **sandbox_ok()) == ("secret_not_granted",)
    # in-process code never gets secrets, even "granted"
    granted = frozenset({"REPORT_API_KEY"})
    assert refuse(builtin(secret_refs=["REPORT_API_KEY"]), granted_secrets=granted) == (
        "secret_not_granted",
    )
    assert refuse(sandboxed(secret_refs=["BAD KEY"]), **sandbox_ok()) == ("policy_unknown_value",)


def test_stop_target_scope() -> None:
    row = builtin(side_effect="stop")
    assert refuse(row) == ("stop_target_out_of_scope",)
    assert refuse(row, stop_target_in_scope=False) == ("stop_target_out_of_scope",)


@pytest.mark.parametrize(
    "change",
    [
        {"lifecycle": "bogus"},
        {"execution_mode": "remote"},
        {"trust": "trusted"},
        {"side_effect": "delete_everything"},
        {"network": "full"},
        {"filesystem": "rw_root"},
        {"creation_method": "magic"},
        {"determinism": "maybe"},
        {"ai_usage": "lots"},
        {"limits": {"gpu": 1}},
        {"limits": {"memory_mb": True}},
        {"limits": {"memory_mb": 8}},
        {"limits": {"max_output_bytes": -1}},
        {"limits": "huge"},
        {"timeout_seconds": 0},
        {"timeout_seconds": 901},
        {"timeout_seconds": 1.5},
        {"policy": {"cpus": "two"}},
        {"policy": {"pids": 2}},
        {"policy": {"root": True}},
        {"policy": ["cpus"]},
        {"permissions": [1]},
        {"secret_refs": [None]},
    ],
)
def test_unknown_values_fail_closed(change: dict[str, Any]) -> None:
    assert "policy_unknown_value" in refuse(builtin(**change))


def test_bad_stage_fails_closed() -> None:
    assert "policy_unknown_value" in refuse(builtin(), stage="later")


def test_refusals_are_ordered_and_complete() -> None:
    row = sandboxed(
        lifecycle="draft",
        execution_mode="inproc",
        permissions=["admin:all"],
        approval_required=True,
        approval_request_id=None,
        ai_usage="required",
        artifact_sha256=None,
        network="allowlist",
        filesystem="read_data_root",
        secret_refs=["REPORT_API_KEY"],
        side_effect="stop",
        limits={"gpu": 1},
    )
    got = refuse(row, python_only=True)
    order = [("lifecycle_*" if c.startswith("lifecycle_") else c) for c in got]
    assert order == sorted(order, key=REFUSAL_ORDER.index)
    assert got[0] == "lifecycle_draft" and got[-1] == "policy_unknown_value"


def test_zz_every_refusal_code_was_produced() -> None:
    # Runs last in this module (pytest keeps definition order).
    assert REFUSAL_CODES | {"lifecycle_*"} <= SEEN, sorted(REFUSAL_CODES - SEEN)


# --- check_eligible: the Phase 2 wrapper ------------------------------------------------------


def test_check_eligible_keeps_phase2_codes() -> None:
    assert registry.check_eligible(builtin(), PERM) == []
    assert registry.check_eligible(builtin(lifecycle="revoked"), PERM) == ["lifecycle_revoked"]
    assert registry.check_eligible(builtin(execution_mode="worker"), PERM) == [
        "execution_mode_unavailable"
    ]
    imported = sandboxed()
    assert registry.check_eligible(imported, PERM) == [
        "execution_mode_unavailable",
        "trust_not_builtin",
        "creation_method_not_builtin",
    ]
    assert registry.check_eligible(sandboxed(trust="untrusted"), PERM)[1] == "untrusted"
    assert registry.check_eligible(builtin(approval_required=True), PERM) == ["approval_required"]
    assert registry.check_eligible(builtin(approval_required=True), PERM, approved=True) == []
    # Phase 3 refusals follow the Phase 2 ones
    assert registry.check_eligible(builtin(ai_usage="optional"), PERM, python_only=True) == [
        "python_only_ai_plugin"
    ]


def test_check_eligible_partial_rows_default_safely() -> None:
    # Phase 2 test doubles carry only the Phase 2 fields
    row = SimpleNamespace(
        lifecycle="active",
        execution_mode="inproc",
        permissions=[],
        approval_required=False,
        trust="builtin",
        creation_method="builtin",
    )
    assert registry.check_eligible(row, PERM) == []


def test_settings_are_read_only_protocol() -> None:
    s = replace(ON, SANDBOX_MAX_MEMORY_MB=64)
    d = resolve_policy(sandboxed(limits={"memory_mb": 256}), PERM, settings=s, **sandbox_ok())
    assert d.policy is not None and d.policy.memory_mb == 64
