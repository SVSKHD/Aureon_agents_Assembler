"""The declarative condition language (app/workflows/conditions.py): validation limits and a
total, side-effect-free evaluator. Pure: no database."""

from __future__ import annotations

import ast
import inspect
from typing import Any

import pytest

from app.workflows import conditions as c
from app.workflows.conditions import MISSING, evaluate, validate

OUT = {"a": {"count": 3, "name": "alpha", "tags": ["x", "y"], "ok": True, "none": None}}


def ref(key: str, path: str | None) -> Any:
    return c.follow_path(OUT.get(key, MISSING), path) if key in OUT else MISSING


def R(path: str) -> dict[str, str]:
    return {"ref": f"step:a.{path}"}


def op(name: str, *args: Any) -> dict[str, Any]:
    return {"op": name, "args": list(args)}


@pytest.mark.parametrize(
    ("node", "run", "reason"),
    [
        (None, True, None),
        (True, True, None),
        (False, False, "condition_false"),
        (op("gt", R("count"), 2), True, None),
        (op("gte", R("count"), 3), True, None),
        (op("lt", R("count"), 3), False, "condition_false"),
        (op("lte", R("count"), 3), True, None),
        (op("eq", R("name"), "alpha"), True, None),
        (op("ne", R("name"), "beta"), True, None),
        (op("eq", R("ok"), 1), False, "condition_false"),  # no bool/number coercion
        (op("eq", R("none"), None), True, None),
        (op("and", op("gt", R("count"), 1), op("eq", R("ok"), True)), True, None),
        (op("or", op("gt", R("count"), 10), op("in", "x", R("tags"))), True, None),
        (op("not", op("exists", R("missing"))), True, None),
        (op("exists", R("count")), True, None),
        (op("eq", op("len", R("tags")), 2), True, None),
        (op("in", R("name"), ["alpha", "beta"]), True, None),
        (op("in", "lph", R("name")), True, None),  # plain substring, no patterns
        (op("eq", {"input": "flag"}, True), True, None),
        # type errors -> false with condition_error, never an exception
        (op("gt", R("name"), 1), False, "condition_error"),
        (op("gt", R("missing"), 1), False, "condition_error"),
        (op("len", R("count")), False, "condition_error"),
        (op("and", R("count")), False, "condition_error"),
        (op("not", R("count")), False, "condition_error"),
        (op("gt", R("count"), 1.5), True, None),
        (op("len", R("tags")), False, "condition_error"),  # non-boolean result
        ({"ref": "step:nope.x"}, False, "condition_error"),
        (op("in", 1, R("name")), False, "condition_error"),
    ],
)
def test_evaluation(node: Any, run: bool, reason: str | None) -> None:
    v = evaluate(node, ref, {"flag": True})
    assert (v.run, v.reason) == (run, reason)


def _deep(depth: int) -> Any:
    node: Any = True
    for _ in range(depth - 1):
        node = op("not", node)
    return node


@pytest.mark.parametrize(
    ("node", "code"),
    [
        (_deep(9), "condition_too_deep"),
        (op("and", *[op("eq", 1, 1) for _ in range(16)]) | {}, None),
        (
            op("or", *[op("and", *[op("eq", i, j) for j in range(8)]) for i in range(8)]),
            "condition_too_large",
        ),
        (op("and", *[True] * 17), "condition_arity"),
        (op("eq", "x" * 257, "y"), "condition_string_too_long"),
        (op("regex", R("name"), "a.*"), "condition_unknown_op"),
        (op("matches", R("name"), "a"), "condition_unknown_op"),
        (op("add", 1, 2), "condition_unknown_op"),
        (op("eq", 1), "condition_arity"),
        (op("not", True, False), "condition_arity"),
        ({"op": "eq", "args": [1, 1], "extra": 1}, "condition_invalid"),
        ({"ref": "steps:a"}, "condition_invalid_ref"),
        ({"ref": "step:A"}, "condition_invalid_ref"),
        ({"input": "Bad-Name"}, "condition_invalid"),
        (op("eq", [1, 2], [1, 2]), "condition_invalid"),  # lists only as `in` haystack
        (op("in", 1, [op("eq", 1, 1)]), "condition_invalid"),
        (op("exists", 1), "condition_invalid"),
        ({"op": "eq", "args": "x"}, "condition_invalid"),
        (op("eq", float("nan"), 1), "condition_invalid"),
        ("__import__('os').system('id')", None),  # a string literal: never executed
    ],
)
def test_validation_limits(node: Any, code: str | None) -> None:
    problems, _ = validate(node)
    assert [p.code for p in problems][:1] == ([code] if code else [])
    if code:
        assert evaluate(node, ref).reason == "condition_error"


def test_node_limit() -> None:
    wide = op("and", *[op("or", *[op("eq", i, j) for j in range(4)]) for i in range(16)])
    problems, _ = validate(wide)
    assert "condition_too_large" in [p.code for p in problems]
    ok = op("and", *[op("eq", i, i) for i in range(16)])
    assert validate(ok)[0] == []


def test_refs_are_reported() -> None:
    _, refs = validate(op("and", op("gt", R("count"), 1), op("eq", {"input": "flag"}, True)))
    assert refs.steps == (("a", "count"),) and refs.inputs == ("flag",)


def test_evaluator_uses_no_dynamic_code() -> None:
    """No eval/exec/compile/regex in the condition module (the language must stay data)."""
    tree = ast.parse(inspect.getsource(c))
    called = {
        n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
    }
    assert not ({"eval", "exec", "compile", "__import__", "search", "fullmatch", "sub"} & called)
    # The only patterns are the fixed ref / input-name syntax checks, applied to the AST's own
    # ref strings, never to evaluated values (the language has no regex operator).
    ev = ast.parse(inspect.getsource(c._eval))
    matched = [n for n in ast.walk(ev) if isinstance(n, ast.Attribute) and n.attr == "match"]
    assert len(matched) == 1


def test_evaluation_never_raises_on_garbage() -> None:
    for node in [object(), {1: 2}, [None], op("eq", object(), 1), {"op": None, "args": None}]:
        v = evaluate(node, ref)
        assert v.run is False and v.reason == "condition_error"

    def boom(key: str, path: str | None) -> Any:
        raise RuntimeError("resolver failed")

    assert evaluate(op("exists", R("count")), boom).reason == "condition_error"
