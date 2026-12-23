"""The runtime API's response models carry exactly the fields of PHASE_3_CONTRACTS.md
section 8 (plus documented optional additions), so the hand-typed Astra types
(`astra-phase3/src/services/runtime.types.ts`) match the OpenAPI schema the backend serves."""

from __future__ import annotations

from typing import Any

from app.schemas import runtime as rt

SUMMARY = {
    "id", "workflow_id", "workflow_version", "title", "status", "paused", "cancel_requested",
    "engine", "python_only", "created_at", "finished_at", "step_counts", "ai_calls",
    "ai_tokens",
}  # fmt: skip
DETAIL_EXTRA = {"budget", "budget_used", "steps", "edges", "correlation_id"}
STEP = {
    # identity
    "id", "key", "name", "status", "skip_reason", "parent_key", "iteration_index",
    # graph
    "depends_on", "trigger_rule", "condition",
    # plugin
    "plugin_id", "plugin_version",
    # execution
    "isolation", "python_only", "attempt", "max_attempts", "error_code", "execution_id",
    "approval_request_id", "artifact_refs",
    # timing
    "ready_at", "started_at", "finished_at",
    # resources
    "queue_ms", "duration_ms", "cpu_ms", "peak_memory_bytes", "resource_source",
    "checkpoint_seq",
}  # fmt: skip
# Optional additions (contract section 0: compatible extension by optional fields).
STEP_ADDITIONS = {
    "fence", "worker_id", "sandbox_id", "policy_violations", "error_class", "execution_status",
}  # fmt: skip
DETAIL_ADDITIONS = {"side_effects"}
GRAPH = {"nodes", "edges", "levels", "plan_sha256"}
GRAPH_ADDITIONS = {"workflow_id", "version", "schema_version"}


def _json_fields(model: Any) -> set[str]:
    schema = model.model_json_schema(by_alias=True, mode="serialization")
    return set(schema["properties"])


def test_summary_fields_match_section_8() -> None:
    assert _json_fields(rt.RuntimeRunSummary) == SUMMARY


def test_detail_fields_match_section_8() -> None:
    assert _json_fields(rt.RuntimeRunDetail) == SUMMARY | DETAIL_EXTRA | DETAIL_ADDITIONS


def test_step_fields_match_section_8() -> None:
    fields = _json_fields(rt.RuntimeStep)
    assert STEP <= fields, STEP - fields
    assert fields - STEP == STEP_ADDITIONS
    # every contract number may be null (unmeasured is null, never 0)
    props = rt.RuntimeStep.model_json_schema()["properties"]
    for name in ("queue_ms", "duration_ms", "cpu_ms", "peak_memory_bytes", "checkpoint_seq"):
        assert {"type": "null"} in props[name]["anyOf"], name


def test_edge_serialises_as_from_to() -> None:
    assert _json_fields(rt.RuntimeEdge) == {"from", "to"}
    edge = rt.RuntimeEdge(from_="a", to="b")
    assert edge.model_dump(by_alias=True) == {"from": "a", "to": "b"}
    assert rt.RuntimeEdge.model_validate({"from": "x", "to": "y"}).from_ == "x"


def test_events_page_and_graph_fields() -> None:
    assert _json_fields(rt.RuntimeEventsPage) == {"items", "last_id"}
    assert _json_fields(rt.RuntimeGraph) == GRAPH | GRAPH_ADDITIONS
    levels = rt.RuntimeGraph.model_json_schema()["properties"]["levels"]
    assert levels["items"]["items"]["type"] == "string"  # string[][]


def test_request_bodies() -> None:
    assert _json_fields(rt.RuntimeControlIn) == {"reason"}
    assert _json_fields(rt.RuntimeRetryIn) == {"step_keys", "paused"}
    assert _json_fields(rt.RuntimeReconcileIn) == {"decision", "note"}
    decision = rt.RuntimeReconcileIn.model_json_schema()["properties"]["decision"]
    assert set(decision["enum"]) == {"done", "not_done"}


def test_trace_event_shape_is_the_observatory_one() -> None:
    from app.schemas.plugins import TraceEventOut

    items = rt.RuntimeEventsPage.model_fields["items"].annotation
    assert items == list[TraceEventOut]
