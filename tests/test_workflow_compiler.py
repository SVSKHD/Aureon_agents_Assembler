"""The workflow v2 compiler (app/workflows/compiler.py): pure DAG validation, schema
compatibility against the pinned versions' JSON schemas, limits and deterministic plans.
No database: plugin metadata comes from the in-process specs."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

import pytest

from app.plugins import demos
from app.plugins.catalogue import load_builtin_catalogue
from app.plugins.contract import PluginSpec, source_checksum
from app.workflows.compiler import (
    CompileError,
    CompileLimits,
    PluginInfo,
    compatible,
    compile_workflow,
    schema_at,
    schema_types,
)
from tests.graph_kit import ALL_SPECS, definition, step


def _info(s: PluginSpec, **over: Any) -> PluginInfo:
    sc = s.schemas()
    info = PluginInfo(
        plugin_id=s.plugin_id,
        version=s.version,
        checksum=source_checksum(s),
        lifecycle="active",
        approval_required=s.security.approval_required,
        execution_mode=s.execution_mode.value,
        ai_usage=s.ai_usage,
        idempotent=s.idempotent,
        side_effect=s.side_effect.value,
        timeout_seconds=s.limits.timeout_seconds,
        input_schema=sc["input"],
        output_schema=sc["output"],
    )
    return replace(info, **over)


INFOS: dict[str, PluginInfo] = {s.ref: _info(s) for s in [*load_builtin_catalogue(), *ALL_SPECS]}


def compile_(defn: dict[str, Any], infos: dict[str, PluginInfo] | None = None, **lim: Any) -> Any:
    return compile_workflow(defn, infos or INFOS, CompileLimits(**lim) if lim else None)


def codes(
    defn: dict[str, Any], infos: dict[str, PluginInfo] | None = None, **lim: Any
) -> list[str]:
    with pytest.raises(CompileError) as err:
        compile_(defn, infos, **lim)
    return err.value.codes


ADD = "test.graph.add"


def diamond() -> dict[str, Any]:
    return definition(
        "t.diamond",
        [
            step("a", ADD, inputs={"x": 1}),
            step("b", ADD, depends_on=["a"], input_refs={"x": "step:a.value"}),
            step("c", ADD, depends_on=["a"], input_refs={"x": "step:a.value"}),
            step(
                "d",
                ADD,
                depends_on=["b", "c"],
                input_refs={"x": "step:b.value", "y": "step:c.value"},
            ),
        ],
    )


# --- valid graphs and the plan --------------------------------------------------------------


def test_plan_levels_edges_and_checksums() -> None:
    c = compile_(diamond())
    assert c.plan["levels"] == [["a"], ["b", "c"], ["d"]]
    assert c.plan["edges"] == [
        {"from": "a", "to": "b"},
        {"from": "a", "to": "c"},
        {"from": "b", "to": "d"},
        {"from": "c", "to": "d"},
    ]
    assert c.plan["plugins"][f"{ADD}@1.0.0"]["checksum"] == INFOS[f"{ADD}@1.0.0"].checksum
    assert c.plan["python_only"] is True and c.plan["max_expanded_steps"] == 4
    assert len(c.plan_sha256) == 64


def test_same_definition_same_plan_hash_and_order_independence() -> None:
    a = compile_(diamond())
    b = compile_(copy.deepcopy(diamond()))
    assert a.plan_sha256 == b.plan_sha256 and a.plan == b.plan
    shuffled = diamond()
    shuffled["steps"] = list(reversed(shuffled["steps"]))
    # step order in the document changes the definition hash but not the graph's levels
    s = compile_(shuffled)
    assert s.plan["levels"] == a.plan["levels"] and s.plan["edges"] == a.plan["edges"]
    changed = diamond()
    changed["steps"][0]["inputs"] = {"x": 2}
    assert compile_(changed).definition_sha256 != a.definition_sha256


def test_a_changed_plugin_checksum_changes_the_plan_hash() -> None:
    other = dict(INFOS)
    other[f"{ADD}@1.0.0"] = replace(INFOS[f"{ADD}@1.0.0"], checksum="0" * 64)
    assert compile_(diamond(), other).plan_sha256 != compile_(diamond()).plan_sha256


@pytest.mark.parametrize("wid", sorted(demos.DEFINITIONS_V2))
def test_demo_definitions_compile(wid: str) -> None:
    c = compile_(demos.DEFINITIONS_V2[wid])
    widest = max(len(level) for level in c.plan["levels"])
    assert widest >= 3  # each demo has a genuinely parallel level
    assert c.plan["python_only"] is True


def test_foreach_counts_expansion_and_is_bounded() -> None:
    d = definition(
        "t.fe",
        [
            step("src", "test.graph.items", inputs={"n": 3}),
            step(
                "each",
                ADD,
                depends_on=["src"],
                foreach={"items": "step:src.items", "max_items": 8},
                inputs={"x": {"$item": ""}},
            ),
            step(
                "sum",
                "test.graph.total",
                depends_on=["each"],
                input_refs={"values": "step:each.value"},
            ),
        ],
    )
    c = compile_(d)
    assert c.plan["max_expanded_steps"] == 3 + 8
    assert codes(d, max_steps=10) == ["too_many_steps"]
    unbounded = copy.deepcopy(d)
    del unbounded["steps"][1]["foreach"]["max_items"]
    assert codes(unbounded) == ["unbounded_foreach"]
    too_big = copy.deepcopy(d)
    too_big["steps"][1]["foreach"]["max_items"] = 1000
    assert codes(too_big) == ["unbounded_foreach"]


# --- negative cases ---------------------------------------------------------------------------


def test_cycle_reports_the_offending_path() -> None:
    d = definition(
        "t.cycle",
        [
            step("a", ADD, inputs={"x": 1}, depends_on=["c"]),
            step("b", ADD, inputs={"x": 1}, depends_on=["a"]),
            step("c", ADD, inputs={"x": 1}, depends_on=["b"]),
            step("z", ADD, inputs={"x": 1}),
        ],
    )
    with pytest.raises(CompileError) as err:
        compile_(d)
    assert err.value.code == "cycle" and err.value.message == "a -> c -> b -> a"


@pytest.mark.parametrize(
    ("steps", "code"),
    [
        ([step("a", ADD, inputs={"x": 1}, depends_on=["a"])], "self_dependency"),
        ([step("a", ADD, inputs={"x": 1}, depends_on=["nope"])], "unknown_dependency"),
        ([step("a", ADD, inputs={"x": 1}), step("a", ADD, inputs={"x": 2})], "duplicate_key"),
        # refs: unknown, forward (not an ancestor), sibling, malformed
        ([step("a", ADD, input_refs={"x": "step:ghost.value"})], "unknown_ref"),
        (
            [step("a", ADD, input_refs={"x": "step:b.value"}), step("b", ADD, inputs={"x": 1})],
            "forward_ref",
        ),
        (
            [
                step("a", ADD, inputs={"x": 1}),
                step("b", ADD, inputs={"x": 1}),
                step("c", ADD, depends_on=["a"], input_refs={"x": "step:b.value"}),
            ],
            "forward_ref",
        ),
        ([step("a", ADD, input_refs={"x": "step:1.value"})], "invalid_ref"),
        ([step("a", ADD, input_refs={"x": "exec:abc"})], "invalid_ref"),
        # schemas
        (
            [
                step("a", ADD, inputs={"x": 1}),
                step("b", ADD, depends_on=["a"], input_refs={"x": "step:a.nope"}),
            ],
            "unknown_output_path",
        ),
        (
            [
                step("a", "test.graph.text", inputs={"x": 1}),
                step("b", ADD, depends_on=["a"], input_refs={"x": "step:a.text"}),
            ],
            "incompatible_schema",
        ),
        (
            [
                step("a", "test.graph.items", inputs={"n": 1}),
                step("b", ADD, depends_on=["a"], input_refs={"x": "step:a.items"}),
            ],
            "incompatible_schema",
        ),
        ([step("a", ADD, inputs={"x": "one"})], "incompatible_schema"),
        ([step("a", ADD, inputs={"x": 1, "z": 2})], "unknown_input"),
        ([step("a", ADD, inputs={"y": 1})], "missing_input"),
        ([step("a", ADD, inputs={"x": {"$input": "undeclared"}})], "unknown_input"),
        (
            [
                step("a", ADD, inputs={"x": 1}),
                step("b", ADD, depends_on=["a"], inputs={"x": 1}, input_refs={"x": "step:a.value"}),
            ],
            "input_conflict",
        ),
        ([step("a", ADD, inputs={"x": {"$item": ""}})], "invalid_foreach"),
        # plugins
        ([step("a", "test.graph.add@^1.0.0", inputs={"x": 1})], "bad_plugin_ref"),
        ([step("a", "test.graph.add@latest", inputs={"x": 1})], "bad_plugin_ref"),
        ([step("a", "test.graph.add@9.9.9", inputs={"x": 1})], "unknown_plugin_version"),
        ([step("a", "test.write.gated", inputs={"text": "x"})], "plugin_not_eligible"),
        ([step("a", "orch.freefall.capabilities")], "plugin_not_eligible"),
        # conditions
        (
            [step("a", ADD, inputs={"x": 1}, when={"op": "regex", "args": [1, 2]})],
            "condition_unknown_op",
        ),
        (
            [
                step("a", ADD, inputs={"x": 1}),
                step(
                    "b",
                    ADD,
                    inputs={"x": 1},
                    when={"op": "gt", "args": [{"ref": "step:a.value"}, 0]},
                ),
            ],
            "forward_ref",
        ),
        (
            [step("a", ADD, inputs={"x": 1}, when={"op": "eq", "args": [{"input": "nope"}, 1]})],
            "unknown_input",
        ),
        # foreach source must be an array
        (
            [
                step("a", ADD, inputs={"x": 1}),
                step(
                    "b",
                    ADD,
                    depends_on=["a"],
                    foreach={"items": "step:a.value", "max_items": 2},
                    inputs={"x": {"$item": ""}},
                ),
            ],
            "incompatible_schema",
        ),
    ],
)
def test_rejections(steps: list[dict[str, Any]], code: str) -> None:
    assert code in codes(definition("t.bad", steps))


def test_shape_errors_are_invalid_definition() -> None:
    for bad in (
        {"schema_version": 2, "id": "t.x", "title": "x", "steps": []},
        {"schema_version": 2, "id": "Bad Id", "title": "x", "steps": [step("a", ADD)]},
        definition("t.x", [step("A", ADD)]),
        definition("t.x", [step("a", ADD, timeout_seconds=901)]),
        definition("t.x", [step("a", ADD, retry={"max_attempts": 11})]),
        definition("t.x", [step("a", ADD, trigger_rule="one_success")]),
        definition("t.x", [step("a", ADD, on_failure="skip")]),
        definition("t.x", [step("a", ADD, surprise=1)]),
    ):
        assert codes(bad) == ["invalid_definition"]


def test_lifecycle_and_python_only() -> None:
    d = definition("t.x", [step("a", ADD, inputs={"x": 1})])
    for state in ("draft", "validated", "pending_approval", "disabled", "revoked"):
        infos = {**INFOS, f"{ADD}@1.0.0": replace(INFOS[f"{ADD}@1.0.0"], lifecycle=state)}
        assert codes(d, infos) == ["plugin_not_active"]
    deprecated = {**INFOS, f"{ADD}@1.0.0": replace(INFOS[f"{ADD}@1.0.0"], lifecycle="deprecated")}
    compile_(d, deprecated)  # executable, with a warning at run time
    ai = {**INFOS, f"{ADD}@1.0.0": replace(INFOS[f"{ADD}@1.0.0"], ai_usage="optional")}
    assert codes(d, ai) == ["python_only_ai_plugin"]
    compile_({**d, "python_only": False}, ai)  # allowed when the run is not python-only


def test_max_parallel_bound() -> None:
    d = definition("t.x", [step("a", ADD, inputs={"x": 1})], max_parallel=8)
    assert codes(d, max_parallel=4) == ["max_parallel_exceeded"]
    assert compile_({**d, "max_parallel": 2}).plan["max_parallel"] == 2


def test_condition_size_limits_surface_as_compile_errors() -> None:
    deep: Any = True
    for _ in range(9):
        deep = {"op": "not", "args": [deep]}
    assert "condition_too_deep" in codes(
        definition("t.x", [step("a", ADD, inputs={"x": 1}, when=deep)])
    )
    long = {"op": "eq", "args": ["x" * 300, "x"]}
    assert "condition_string_too_long" in codes(
        definition("t.x", [step("a", ADD, inputs={"x": 1}, when=long)])
    )


def test_all_problems_are_reported() -> None:
    d = definition(
        "t.many",
        [
            step("a", ADD, inputs={"x": "s"}),
            step("b", ADD, inputs={"q": 1}),
            step("c", "test.graph.add@9.0.0"),
        ],
    )
    found = codes(d)
    assert {
        "incompatible_schema",
        "unknown_input",
        "missing_input",
        "unknown_plugin_version",
    } <= set(found)


# --- schema helpers -------------------------------------------------------------------------


def test_schema_helpers_follow_refs_anyof_and_additional_properties() -> None:
    out = INFOS["data.table.filter@1.0.0"].output_schema
    table = schema_at(out, out, ["table"])
    assert schema_types(table, out) == frozenset({"object"})
    assert schema_types(schema_at(out, out, ["table", "rows"]), out) == frozenset({"array"})
    assert schema_types(schema_at(out, out, ["matched"]), out) == frozenset({"integer"})
    res = INFOS["report.json.result@1.0.0"].output_schema
    assert schema_at(res, res, ["result", "anything", "deep"]) is not None  # open object
    assert compatible(frozenset({"integer"}), frozenset({"number"}))
    assert not compatible(frozenset({"string"}), frozenset({"integer"}))
    assert compatible(None, frozenset({"string"}))
