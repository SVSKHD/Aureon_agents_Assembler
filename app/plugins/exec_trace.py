"""Phase 3 trace content derived from a plugin execution row (workstream F).

The executor fills the Phase 3 accounting columns of `plugins.executions` (isolation, worker,
sandbox, fence, queue, CPU, peak memory, resource source, policy digest and violations). The
engine writes `plugin_execution_started` / `plugin_execution_finished` from its executor hooks.
These helpers let those hooks put the same facts on the durable trace, so a trace alone
reflects how each attempt ran, and add the section 7 events the row implies:

- `sandbox_started` when the attempt is about to run in a sandbox (isolation is not inproc);
- `sandbox_finished` when it ran in one (it has a sandbox id);
- `isolation_refused` when it was refused for missing or insufficient isolation;
- `policy_violation` when the workload broke its execution policy. The engine already writes
  the python-only one (`python_only_model_call`), so that code is left to the engine.

Ids, codes and numbers only: no input values, no secrets, no host paths. A value that was not
measured is left out, never written as 0.
"""

from __future__ import annotations

from typing import Any

from app.models.plugins import PluginExecution

PYTHON_ONLY_CODE = "python_only_model_call"
MAX_VIOLATIONS = 8


def _present(values: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v is not None}


def accounting(row: PluginExecution) -> dict[str, Any]:
    """Execution accounting for an event's `detail` (measured values only)."""
    return _present(
        {
            "isolation": row.isolation,
            "worker_id": row.worker_id,
            "sandbox_id": row.sandbox_id,
            "fence": row.fence,
            "queue_ms": row.queue_ms,
            "cpu_ms": row.cpu_ms,
            "peak_memory_bytes": row.peak_memory_bytes,
            "resource_source": row.resource_source,
            "policy_digest": row.policy_digest,
        }
    )


def _violation_codes(row: PluginExecution) -> list[str]:
    out: list[str] = []
    for v in list(row.policy_violations or [])[:MAX_VIOLATIONS]:
        code = v.get("code") if isinstance(v, dict) else v
        if isinstance(code, str):
            out.append(code[:64])
    return out


def started_events(row: PluginExecution) -> list[tuple[str, dict[str, Any]]]:
    """Events to add next to `plugin_execution_started`: (event, detail)."""
    if row.isolation and row.isolation != "inproc":
        return [("sandbox_started", _present({"isolation": row.isolation, "fence": row.fence}))]
    return []


def finished_events(row: PluginExecution) -> list[tuple[str, dict[str, Any]]]:
    """Events to add next to `plugin_execution_finished`: (event, detail)."""
    out: list[tuple[str, dict[str, Any]]] = []
    if row.sandbox_id:
        out.append(("sandbox_finished", {"status": row.status, **accounting(row)}))
    if row.error_class == "isolation_unavailable":
        out.append(
            (
                "isolation_refused",
                _present({"code": row.error_code, "isolation": row.isolation}),
            )
        )
    if (
        row.error_class == "policy_violation" or row.policy_violations
    ) and row.error_code != PYTHON_ONLY_CODE:
        out.append(
            (
                "policy_violation",
                _present(
                    {
                        "code": row.error_code or "policy_violation",
                        "violations": _violation_codes(row) or None,
                        "isolation": row.isolation,
                    }
                ),
            )
        )
    return out


__all__ = ["accounting", "finished_events", "started_events"]
