"""The declarative condition language (PHASE_3_CONTRACTS.md section 6.1).

A condition is a JSON AST, never code:

* literal: null, true/false, a number, a string (<= 256 characters), or a list of literals
  (only as the second argument of `in`);
* ``{"ref": "step:<key>[.path]"}``: a value in an ancestor step's output;
* ``{"input": "<name>"}``: a run input;
* ``{"op": <op>, "args": [...]}`` with op one of
  ``eq ne gt gte lt lte and or not in exists len``.

Limits: depth <= 8, nodes <= 64, string literals <= 256 characters. There are no regular
expressions, no arithmetic and no function calls; nothing is ever passed to eval/exec/compile.

Evaluation is total and side-effect free: it never raises. A type error (comparing a number
with a string, `len` of a number, a missing ref outside `exists`, ...) makes the whole
condition false with reason `condition_error`; a well-typed false is `condition_false`.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from app.workflows.definition import GRAPH_REF_RE, INPUT_NAME_PATTERN

MAX_DEPTH: Final = 8
MAX_NODES: Final = 64
MAX_STRING: Final = 256
MAX_LIST: Final = 64

COMPARE_OPS: Final = frozenset({"eq", "ne", "gt", "gte", "lt", "lte"})
OPS: Final = COMPARE_OPS | frozenset({"and", "or", "not", "in", "exists", "len"})
_ARITY: Final[dict[str, tuple[int, int]]] = {
    **{op: (2, 2) for op in COMPARE_OPS},
    "and": (1, 16),
    "or": (1, 16),
    "not": (1, 1),
    "in": (2, 2),
    "exists": (1, 1),
    "len": (1, 1),
}


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Final = _Missing()


@dataclass(frozen=True, slots=True)
class ConditionProblem:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class Refs:
    """What a condition reads: step refs (key, path) and run input names."""

    steps: tuple[tuple[str, str | None], ...]
    inputs: tuple[str, ...]


def _is_literal(node: Any) -> bool:
    return node is None or isinstance(node, bool | int | float | str)


def validate(node: Any) -> tuple[list[ConditionProblem], Refs]:
    """Structural validation. Returns (problems, refs read)."""
    input_re = INPUT_NAME_PATTERN
    problems: list[ConditionProblem] = []
    steps: list[tuple[str, str | None]] = []
    inputs: list[str] = []
    count = 0

    def bad(code: str, message: str) -> None:
        if len(problems) < 20:
            problems.append(ConditionProblem(code, message))

    def walk(n: Any, depth: int, *, list_ok: bool = False) -> None:
        nonlocal count
        count += 1
        if count > MAX_NODES:
            if count == MAX_NODES + 1:
                bad("condition_too_large", f"more than {MAX_NODES} nodes")
            return
        if depth > MAX_DEPTH:
            bad("condition_too_deep", f"deeper than {MAX_DEPTH}")
            return
        if isinstance(n, str):
            if len(n) > MAX_STRING:
                bad("condition_string_too_long", f"string literal over {MAX_STRING} characters")
            return
        if isinstance(n, float) and not math.isfinite(n):
            bad("condition_invalid", "non-finite number")
            return
        if _is_literal(n):
            return
        if isinstance(n, list):
            if not list_ok:
                bad("condition_invalid", "a list is only allowed as the second argument of in")
                return
            if len(n) > MAX_LIST:
                bad("condition_too_large", f"list literal over {MAX_LIST} items")
                return
            for item in n:
                if not _is_literal(item):
                    bad("condition_invalid", "list literals hold literals only")
                    return
                walk(item, depth + 1)
            return
        if not isinstance(n, dict):
            bad("condition_invalid", f"unsupported node {type(n).__name__}")
            return
        if set(n) == {"ref"}:
            ref = n["ref"]
            m = GRAPH_REF_RE.match(ref) if isinstance(ref, str) else None
            if m is None:
                bad("condition_invalid_ref", "ref must be step:<key>[.path]")
                return
            steps.append((m.group("key"), m.group("path")))
            return
        if set(n) == {"input"}:
            name = n["input"]
            if not isinstance(name, str) or not input_re.match(name):
                bad("condition_invalid", "input must name a run input")
                return
            inputs.append(name)
            return
        if set(n) != {"op", "args"}:
            bad("condition_invalid", "node must be {op, args}, {ref} or {input}")
            return
        op, args = n["op"], n["args"]
        if op not in OPS:
            bad("condition_unknown_op", f"unknown op {str(op)[:20]!r}")
            return
        if not isinstance(args, list):
            bad("condition_invalid", "args must be a list")
            return
        lo, hi = _ARITY[op]
        if not lo <= len(args) <= hi:
            bad("condition_arity", f"{op} takes {lo}..{hi} arguments")
            return
        if op == "exists" and not (isinstance(args[0], dict) and set(args[0]) <= {"ref", "input"}):
            bad("condition_invalid", "exists takes a ref or an input")
            return
        for i, a in enumerate(args):
            walk(a, depth + 1, list_ok=(op == "in" and i == 1))

    walk(node, 1)
    return problems, Refs(tuple(steps), tuple(inputs))


# --- evaluation -------------------------------------------------------------------------------


class _TypeErr(Exception):
    pass


Resolver = Callable[[str, str | None], Any]  # (step key, path) -> value | MISSING


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "object"
    return "other"


def _equal(a: Any, b: Any) -> bool:
    ka, kb = _kind(a), _kind(b)
    if ka != kb:
        return False  # true != 1, "1" != 1: no coercion
    if ka == "list":
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b, strict=True))
    if ka == "object":
        return set(a) == set(b) and all(_equal(a[k], b[k]) for k in a)
    return bool(a == b)


def _order(op: str, a: Any, b: Any) -> bool:
    ka, kb = _kind(a), _kind(b)
    if ka != kb or ka not in ("number", "string"):
        raise _TypeErr
    if op == "gt":
        return bool(a > b)
    if op == "gte":
        return bool(a >= b)
    if op == "lt":
        return bool(a < b)
    return bool(a <= b)


def _eval(n: Any, ref: Resolver, run_inputs: dict[str, Any]) -> Any:
    if _is_literal(n):
        return n
    if isinstance(n, list):
        return list(n)
    if "ref" in n:
        m = GRAPH_REF_RE.match(n["ref"])
        assert m is not None
        return ref(m.group("key"), m.group("path"))
    if "input" in n:
        return run_inputs.get(n["input"], MISSING)
    op, args = n["op"], n["args"]
    if op == "exists":
        return _eval(args[0], ref, run_inputs) is not MISSING
    if op == "and":
        for a in args:
            v = _eval(a, ref, run_inputs)
            if not isinstance(v, bool):
                raise _TypeErr
            if not v:
                return False
        return True
    if op == "or":
        for a in args:
            v = _eval(a, ref, run_inputs)
            if not isinstance(v, bool):
                raise _TypeErr
            if v:
                return True
        return False
    vals = [_eval(a, ref, run_inputs) for a in args]
    if any(v is MISSING for v in vals):
        raise _TypeErr
    if op == "not":
        if not isinstance(vals[0], bool):
            raise _TypeErr
        return not vals[0]
    if op == "eq":
        return _equal(vals[0], vals[1])
    if op == "ne":
        return not _equal(vals[0], vals[1])
    if op in ("gt", "gte", "lt", "lte"):
        return _order(op, vals[0], vals[1])
    if op == "len":
        if not isinstance(vals[0], str | list | dict):
            raise _TypeErr
        return len(vals[0])
    if op == "in":
        needle, hay = vals
        if isinstance(hay, list):
            return any(_equal(needle, h) for h in hay)
        if isinstance(hay, str):
            if not isinstance(needle, str):
                raise _TypeErr
            return needle in hay  # plain substring: no pattern language
        if isinstance(hay, dict):
            if not isinstance(needle, str):
                raise _TypeErr
            return needle in hay
        raise _TypeErr
    raise _TypeErr  # unreachable for validated nodes


@dataclass(frozen=True, slots=True)
class Verdict:
    run: bool
    reason: str | None  # None when run; 'condition_false' | 'condition_error'


def evaluate(node: Any, ref: Resolver, run_inputs: dict[str, Any] | None = None) -> Verdict:
    """Total: never raises. A condition that is not exactly `true` does not run the step."""
    if node is None:
        return Verdict(True, None)
    problems, _ = validate(node)
    if problems:
        return Verdict(False, "condition_error")
    try:
        value = _eval(node, ref, run_inputs or {})
    except Exception:  # _TypeErr, or anything unexpected: a condition never raises
        return Verdict(False, "condition_error")
    if value is True:
        return Verdict(True, None)
    if value is False:
        return Verdict(False, "condition_false")
    return Verdict(False, "condition_error")  # non-boolean result


def follow_path(value: Any, path: str | None) -> Any:
    """Read `a.b.0.c` from a JSON value; MISSING when any segment is absent."""
    if not path:
        return value
    cur = value
    for seg in path.split("."):
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return MISSING
    return cur


__all__ = [
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_STRING",
    "MISSING",
    "OPS",
    "ConditionProblem",
    "Refs",
    "Verdict",
    "evaluate",
    "follow_path",
    "validate",
]
