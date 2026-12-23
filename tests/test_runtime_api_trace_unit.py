"""Trace content derived from execution rows (app/plugins/exec_trace.py): measured values only,
the section 7 sandbox / isolation / policy events, ids and codes only."""

from __future__ import annotations

import uuid
from typing import Any

from app.models.plugins import PluginExecution
from app.plugins import exec_trace


def _row(**kw: Any) -> PluginExecution:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "status": "succeeded",
        "isolation": "inproc",
        "worker_id": "w1",
        "sandbox_id": None,
        "fence": 3,
        "queue_ms": None,
        "cpu_ms": None,
        "peak_memory_bytes": None,
        "resource_source": "unknown",
        "policy_digest": None,
        "policy_violations": [],
        "error_class": None,
        "error_code": None,
    }
    base.update(kw)
    return PluginExecution(**base)


def test_accounting_leaves_unmeasured_values_out() -> None:
    acc = exec_trace.accounting(_row(cpu_ms=0, queue_ms=12))
    assert acc == {
        "isolation": "inproc",
        "worker_id": "w1",
        "fence": 3,
        "queue_ms": 12,
        "cpu_ms": 0,  # a measured 0 stays 0
        "resource_source": "unknown",
    }
    assert "peak_memory_bytes" not in acc


def test_inproc_success_adds_no_events() -> None:
    row = _row()
    assert exec_trace.started_events(row) == []
    assert exec_trace.finished_events(row) == []


def test_sandbox_events() -> None:
    started = _row(isolation="runc_hardened", status="running")
    assert exec_trace.started_events(started) == [
        ("sandbox_started", {"isolation": "runc_hardened", "fence": 3})
    ]
    done = _row(isolation="runc_hardened", sandbox_id="abc123", cpu_ms=9,
                peak_memory_bytes=13_000_000, resource_source="rusage")  # fmt: skip
    (event, detail), *_ = exec_trace.finished_events(done)
    assert event == "sandbox_finished"
    assert detail["sandbox_id"] == "abc123" and detail["peak_memory_bytes"] == 13_000_000
    assert detail["status"] == "succeeded"


def test_isolation_refused_and_policy_violation() -> None:
    refused = _row(status="refused", isolation=None, error_class="isolation_unavailable",
                   error_code="isolation_insufficient")  # fmt: skip
    assert exec_trace.finished_events(refused) == [
        ("isolation_refused", {"code": "isolation_insufficient"})
    ]
    violations = [{"code": "network", "detail": "x" * 500}, "fs_write"]
    bad = _row(status="failed", isolation="runc_hardened", sandbox_id="c1",
               error_class="policy_violation", error_code="policy_violation",
               policy_violations=violations)  # fmt: skip
    events = dict(exec_trace.finished_events(bad))
    assert set(events) == {"sandbox_finished", "policy_violation"}
    assert events["policy_violation"]["violations"] == ["network", "fs_write"]
    assert "x" * 100 not in str(events)  # codes only, no free text
    # the python-only violation is the engine's own event: not duplicated here
    py = _row(status="failed", error_class="policy_violation",
              error_code="python_only_model_call")  # fmt: skip
    assert exec_trace.finished_events(py) == []
