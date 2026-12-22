"""Transformation plugins: filter, sort, group/aggregate, dedupe, missing values, column
transforms, joins and unit normalisation. Every operation is a structured, closed set of
options validated by pydantic: no expression strings, no eval."""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from app.plugins.contract import Category, PluginContext, Strict
from app.plugins.library.common import (
    DataFreeError,
    SafePattern,
    cast_value,
    check_rows,
    fail,
    is_num,
    make,
    new_table,
    require_columns,
    safe_reason,
    safe_regex,
    to_float,
    unique_name,
    with_columns,
)
from app.plugins.library.types import (
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    MAX_NAME_CHARS,
    TABLE,
    TABLE_TO_SMALL,
    Column,
    DType,
    Issue,
    Scalar,
    Table,
    TableInput,
    TableOutput,
)

ColName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]


def _key(v: Scalar) -> tuple[str, Any]:
    """Type-aware equality key: 1 == 1.0, True != 1, "1" != 1."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, int | float):
        return ("n", float(v))
    if v is None:
        return ("z", None)
    return ("s", v)


# --- filter ---------------------------------------------------------------------------------

CondOp = Literal[
    "eq",
    "ne",
    "lt",
    "le",
    "gt",
    "ge",
    "in",
    "not_in",
    "is_null",
    "not_null",
    "contains",
    "startswith",
    "endswith",
    "matches",
]


class Condition(Strict):
    column: ColName
    op: CondOp
    value: Scalar | list[Scalar] = None
    case_sensitive: bool = True

    @model_validator(mode="after")
    def _shape(self) -> Condition:
        listy = self.op in ("in", "not_in")
        if listy != isinstance(self.value, list):
            raise DataFreeError(f"{self.op} needs {'a list' if listy else 'a single'} value")
        if isinstance(self.value, list) and len(self.value) > 1000:
            raise DataFreeError("at most 1000 values")
        if self.op in ("contains", "startswith", "endswith", "matches") and not isinstance(
            self.value, str
        ):
            raise DataFreeError(f"{self.op} needs a string value")
        return self


class AllOf(Strict):
    all: list[Predicate] = Field(min_length=1, max_length=50)


class AnyOf(Strict):
    any: list[Predicate] = Field(min_length=1, max_length=50)


class NotOf(Strict):
    not_: Predicate = Field(alias="not")


Predicate = Condition | AllOf | AnyOf | NotOf
AllOf.model_rebuild()
AnyOf.model_rebuild()
NotOf.model_rebuild()


class FilterConfig(Strict):
    where: Predicate


class FilterOutput(Strict):
    table: Table
    matched: int
    removed: int


def _walk_pred(p: Predicate, depth: int, conds: list[Condition]) -> None:
    if depth > 8:
        fail("predicate_too_deep", "predicates nest at most 8 levels")
    if isinstance(p, Condition):
        conds.append(p)
        if len(conds) > 200:
            fail("predicate_too_large", "at most 200 conditions")
    elif isinstance(p, AllOf):
        for q in p.all:
            _walk_pred(q, depth + 1, conds)
    elif isinstance(p, AnyOf):
        for q in p.any:
            _walk_pred(q, depth + 1, conds)
    else:
        _walk_pred(p.not_, depth + 1, conds)


def _fold(v: Any, cs: bool) -> Any:
    return v if cs or not isinstance(v, str) else v.casefold()


def _cond(c: Condition, row: dict[str, Scalar], regex: dict[int, SafePattern]) -> bool:
    v = row.get(c.column)
    if c.op == "is_null":
        return v is None or v == ""
    if c.op == "not_null":
        return not (v is None or v == "")
    if v is None:
        return c.op in ("ne", "not_in")
    cs = c.case_sensitive
    if c.op in ("eq", "ne"):
        same = _key(_fold(v, cs)) == _key(_fold(c.value, cs))
        return same if c.op == "eq" else not same
    if c.op in ("in", "not_in"):
        keys = {_key(_fold(x, cs)) for x in c.value}  # type: ignore[union-attr]
        hit = _key(_fold(v, cs)) in keys
        return hit if c.op == "in" else not hit
    if c.op in ("lt", "le", "gt", "ge"):
        a, b = _fold(v, cs), _fold(c.value, cs)
        if is_num(a) and is_num(b):
            return _compare(c.op, float(a), float(b))
        if isinstance(a, str) and isinstance(b, str):
            return _compare(c.op, a, b)
        return False
    if not isinstance(v, str):
        return False
    if c.op == "matches":
        pat = regex[id(c)]
        pat.check(v)
        return pat.compiled.search(v) is not None
    s, needle = _fold(v, cs), _fold(c.value, cs)
    if c.op == "contains":
        return bool(needle in s)
    if c.op == "startswith":
        return bool(s.startswith(needle))
    return bool(s.endswith(needle))


def _compare(op: str, a: Any, b: Any) -> bool:
    return bool({"lt": a < b, "le": a <= b, "gt": a > b, "ge": a >= b}[op])


def _eval(p: Predicate, row: dict[str, Scalar], regex: dict[int, SafePattern]) -> bool:
    if isinstance(p, Condition):
        return _cond(p, row, regex)
    if isinstance(p, AllOf):
        return all(_eval(q, row, regex) for q in p.all)
    if isinstance(p, AnyOf):
        return any(_eval(q, row, regex) for q in p.any)
    return not _eval(p.not_, row, regex)


def filter_rows(ctx: PluginContext, inp: TableInput, cfg: FilterConfig) -> FilterOutput:
    t = inp.table
    conds: list[Condition] = []
    _walk_pred(cfg.where, 0, conds)
    require_columns(t, [c.column for c in conds])
    regex = {
        id(c): safe_regex(str(c.value), () if c.case_sensitive else ("ignorecase",))
        for c in conds
        if c.op == "matches"
    }
    kept = [dict(r) for r in t.rows if _eval(cfg.where, r, regex)]
    return FilterOutput(
        table=new_table(t.columns, kept), matched=len(kept), removed=len(t.rows) - len(kept)
    )


# --- sort -----------------------------------------------------------------------------------


class SortKey(Strict):
    column: ColName
    descending: bool = False
    nulls: Literal["first", "last"] = "last"


class SortConfig(Strict):
    by: list[SortKey] = Field(min_length=1, max_length=10)


def _rank_key(v: Scalar) -> tuple[int, Any]:
    if isinstance(v, bool):
        return (2, int(v))
    if isinstance(v, int | float):
        return (0, v)
    return (1, v)


def sort_rows(ctx: PluginContext, inp: TableInput, cfg: SortConfig) -> TableOutput:
    t = inp.table
    require_columns(t, [k.column for k in cfg.by])
    rows = [dict(r) for r in t.rows]
    for k in reversed(cfg.by):  # stable multi-pass: last key first
        nulls = [r for r in rows if r.get(k.column) is None]
        vals = [r for r in rows if r.get(k.column) is not None]
        col = k.column
        vals.sort(key=lambda r: _rank_key(r[col]), reverse=k.descending)
        rows = nulls + vals if k.nulls == "first" else vals + nulls
    return TableOutput(table=new_table(t.columns, rows))


# --- group + aggregate ----------------------------------------------------------------------

AggOp = Literal["count", "count_distinct", "sum", "mean", "median", "min", "max", "first", "last"]


class Aggregation(Strict):
    op: AggOp
    column: ColName | None = None
    name: ColName | None = None

    @model_validator(mode="after")
    def _col(self) -> Aggregation:
        if self.column is None and self.op != "count":
            raise DataFreeError(f"{self.op} needs a column")
        return self


class AggregateConfig(Strict):
    group_by: list[ColName] = Field(default_factory=list, max_length=20)
    aggregations: list[Aggregation] = Field(min_length=1, max_length=50)


def _agg(op: str, vals: list[Scalar]) -> Scalar:
    present = [v for v in vals if v is not None]
    if op == "count":
        return len(present)
    if op == "count_distinct":
        return len({_key(v) for v in present})
    if op == "first":
        return present[0] if present else None
    if op == "last":
        return present[-1] if present else None
    if op in ("min", "max"):
        if not present:
            return None
        if all(is_num(v) for v in present) or all(isinstance(v, str) for v in present):
            ordered: list[Any] = present
            best: Scalar = min(ordered) if op == "min" else max(ordered)
            return best
        fail("mixed_types", f"{op} needs all-numeric or all-text values")
    if not all(is_num(v) for v in present):
        fail("not_numeric", f"{op} needs numeric values")
    nums: list[float | int] = present  # type: ignore[assignment]
    if not nums:
        return None
    if op == "sum":
        total = math.fsum(nums)
        return int(total) if all(isinstance(v, int) for v in nums) else total
    if op == "mean":
        return math.fsum(nums) / len(nums)
    return float(statistics.median(nums))


def aggregate(ctx: PluginContext, inp: TableInput, cfg: AggregateConfig) -> TableOutput:
    t = inp.table
    require_columns(t, [*cfg.group_by, *(a.column for a in cfg.aggregations if a.column)])
    groups: dict[tuple[Any, ...], list[dict[str, Scalar]]] = {}
    for r in t.rows:
        groups.setdefault(tuple(_key(r.get(g)) for g in cfg.group_by), []).append(r)
    if not cfg.group_by and not groups:
        groups[()] = []
    taken = set(cfg.group_by)
    cols = [Column(name=g, dtype=t.dtype(g)) for g in cfg.group_by]
    specs: list[tuple[str, Aggregation]] = []
    for a in cfg.aggregations:
        out = unique_name(a.name or (f"{a.op}_{a.column}" if a.column else "count"), taken)
        dtype: DType
        if a.op in ("count", "count_distinct"):
            dtype = "integer"
        elif a.op in ("mean", "median"):
            dtype = "number"
        elif a.op == "sum":
            dtype = "integer" if t.dtype(a.column or "") == "integer" else "number"
        else:
            dtype = t.dtype(a.column or "")
        cols.append(Column(name=out, dtype=dtype))
        specs.append((out, a))
    rows: list[dict[str, Scalar]] = []
    for members in groups.values():
        row: dict[str, Scalar] = {g: members[0].get(g) if members else None for g in cfg.group_by}
        for out, a in specs:
            vals: list[Scalar] = (
                [m.get(a.column) for m in members] if a.column else [1] * len(members)
            )
            row[out] = _agg(a.op, vals)
        rows.append(row)
    return TableOutput(table=new_table(cols, rows))


# --- dedupe ---------------------------------------------------------------------------------


class DedupeConfig(Strict):
    keys: list[ColName] | None = Field(
        default=None, max_length=50, description="default: all columns"
    )
    keep: Literal["first", "last"] = "first"
    normalize_text: bool = Field(default=False, description="trim + casefold text for matching")


class DedupeOutput(Strict):
    table: Table
    removed: int
    duplicate_groups: int


def dedupe(ctx: PluginContext, inp: TableInput, cfg: DedupeConfig) -> DedupeOutput:
    t = inp.table
    keys = cfg.keys if cfg.keys is not None else t.names
    require_columns(t, keys)

    def k(r: dict[str, Scalar]) -> tuple[Any, ...]:
        out = []
        for c in keys:
            v = r.get(c)
            if cfg.normalize_text and isinstance(v, str):
                v = " ".join(v.split()).casefold()
            out.append(_key(v))
        return tuple(out)

    chosen: dict[tuple[Any, ...], int] = {}
    counts: dict[tuple[Any, ...], int] = {}
    for i, r in enumerate(t.rows):
        key = k(r)
        counts[key] = counts.get(key, 0) + 1
        if key not in chosen or cfg.keep == "last":
            chosen[key] = i
    keep_idx = sorted(chosen.values())
    rows = [dict(t.rows[i]) for i in keep_idx]
    return DedupeOutput(
        table=new_table(t.columns, rows),
        removed=len(t.rows) - len(rows),
        duplicate_groups=sum(1 for n in counts.values() if n > 1),
    )


# --- missing values -------------------------------------------------------------------------


class MissingConfig(Strict):
    columns: list[ColName] | None = Field(default=None, max_length=MAX_COLUMNS)
    markers: list[str] = Field(
        default_factory=lambda: ["", "na", "n/a", "null", "none", "nan", "-"],
        max_length=50,
        description="text treated as missing (compared trimmed, case-insensitive)",
    )
    max_row_indexes: int = Field(default=1000, ge=0, le=10_000)


class MissingColumn(Strict):
    name: str
    missing: int
    pct: float


class MissingOutput(Strict):
    row_count: int
    complete_rows: int
    rows_with_missing: int
    row_indexes: list[int]
    columns: list[MissingColumn]


def detect_missing(ctx: PluginContext, inp: TableInput, cfg: MissingConfig) -> MissingOutput:
    t = inp.table
    cols = cfg.columns if cfg.columns is not None else t.names
    require_columns(t, cols)
    markers = {m.strip().casefold() for m in cfg.markers}
    per = dict.fromkeys(cols, 0)
    idx: list[int] = []
    incomplete = 0
    for i, r in enumerate(t.rows):
        bad = False
        for c in cols:
            v = r.get(c)
            if v is None or (isinstance(v, str) and v.strip().casefold() in markers):
                per[c] += 1
                bad = True
        if bad:
            incomplete += 1
            if len(idx) < cfg.max_row_indexes:
                idx.append(i)
    n = len(t.rows)
    return MissingOutput(
        row_count=n,
        complete_rows=n - incomplete,
        rows_with_missing=incomplete,
        row_indexes=idx,
        columns=[
            MissingColumn(name=c, missing=m, pct=round(100 * m / n, 4) if n else 0.0)
            for c, m in per.items()
        ],
    )


# --- column transforms ----------------------------------------------------------------------


class Operand(Strict):
    column: ColName | None = None
    const: float | None = None

    @model_validator(mode="after")
    def _one(self) -> Operand:
        if (self.column is None) == (self.const is None):
            raise DataFreeError("an operand is exactly one of column or const")
        if self.const is not None and not math.isfinite(self.const):
            raise DataFreeError("const must be finite")
        return self


class ArithOp(Strict):
    op: Literal["arith"]
    target: ColName
    left: Operand
    operator: Literal["+", "-", "*", "/", "%", "min", "max"]
    right: Operand
    digits: int | None = Field(default=None, ge=0, le=12)


class StringOp(Strict):
    op: Literal["string"]
    column: ColName
    fn: Literal["upper", "lower", "title", "strip", "casefold", "collapse_whitespace"]
    target: ColName | None = None


class CastOp(Strict):
    op: Literal["cast"]
    column: ColName
    to: Literal["string", "integer", "number", "boolean", "date", "datetime"]
    on_error: Literal["fail", "null"] = "fail"


class RoundOp(Strict):
    op: Literal["round"]
    column: ColName
    digits: int = Field(ge=0, le=12)


class FillNullOp(Strict):
    op: Literal["fill_null"]
    column: ColName
    value: Scalar


class ConcatOp(Strict):
    op: Literal["concat"]
    columns: list[ColName] = Field(min_length=1, max_length=20)
    separator: str = Field(default=" ", max_length=10)
    target: ColName


ColumnOp = Annotated[
    ArithOp | StringOp | CastOp | RoundOp | FillNullOp | ConcatOp, Field(discriminator="op")
]


class TransformConfig(Strict):
    ops: list[ColumnOp] = Field(min_length=1, max_length=50)


class TransformOutput(Strict):
    table: Table
    null_results: int = Field(description="cells set to null (division by zero, bad cast...)")


_ARITH: dict[str, Callable[[float, float], float]] = {
    "+": lambda a, b: a + b,
    "-": lambda a, b: a - b,
    "*": lambda a, b: a * b,
    "/": lambda a, b: a / b,
    "%": lambda a, b: math.fmod(a, b),
    "min": min,
    "max": max,
}
_STR: dict[str, Callable[[str], str]] = {
    "upper": str.upper,
    "lower": str.lower,
    "title": str.title,
    "strip": str.strip,
    "casefold": str.casefold,
    "collapse_whitespace": lambda s: " ".join(s.split()),
}


def _operand(o: Operand, r: dict[str, Scalar]) -> float | None:
    return o.const if o.column is None else to_float(r.get(o.column))


def transform_columns(ctx: PluginContext, inp: TableInput, cfg: TransformConfig) -> TransformOutput:
    t = inp.table
    rows = [dict(r) for r in t.rows]
    cols = list(t.columns)
    nulls = 0

    def dtype_of(name: str) -> DType:
        return next((c.dtype for c in cols if c.name == name), "unknown")

    def need(*names: str | None) -> None:
        missing = [n for n in names if n is not None and n not in {c.name for c in cols}]
        if missing:
            fail("unknown_column", f"unknown column(s): {', '.join(m[:40] for m in missing)}")

    for op in cfg.ops:
        new_col: Column | None = None
        if isinstance(op, ArithOp):
            need(op.left.column, op.right.column)
            fn = _ARITH[op.operator]
            all_int = (
                op.operator in ("+", "-", "*", "min", "max")
                and all(
                    (o.column is not None and dtype_of(o.column) == "integer")
                    or (o.const is not None and float(o.const).is_integer())
                    for o in (op.left, op.right)
                )
                and op.digits is None
            )
            for r in rows:
                a, b = _operand(op.left, r), _operand(op.right, r)
                res: float | None = None
                if a is not None and b is not None:
                    try:
                        res = fn(a, b)
                    except (ZeroDivisionError, ValueError, OverflowError):
                        res = None
                if res is not None and not math.isfinite(res):
                    res = None
                if res is None:
                    nulls += 1
                    r[op.target] = None
                elif all_int:
                    r[op.target] = int(res)
                else:
                    r[op.target] = round(res, op.digits) if op.digits is not None else res
            new_col = Column(name=op.target, dtype="integer" if all_int else "number")
        elif isinstance(op, StringOp):
            need(op.column)
            sfn = _STR[op.fn]
            target = op.target or op.column
            for r in rows:
                v = r.get(op.column)
                r[target] = sfn(v)[:MAX_CELL_CHARS] if isinstance(v, str) else v
            new_col = Column(name=target, dtype=dtype_of(op.column))
        elif isinstance(op, CastOp):
            need(op.column)
            for i, r in enumerate(rows):
                try:
                    r[op.column] = cast_value(r.get(op.column), op.to)
                except (ValueError, TypeError, OverflowError):
                    if op.on_error == "fail":
                        fail("cast_failed", f"row {i}: cannot cast {op.column[:40]} to {op.to}")
                    r[op.column] = None
                    nulls += 1
            new_col = Column(name=op.column, dtype=op.to)
        elif isinstance(op, RoundOp):
            need(op.column)
            for r in rows:
                v = r.get(op.column)
                if is_num(v):
                    r[op.column] = round(float(v), op.digits) if op.digits else round(v)
            old = dtype_of(op.column)
            rounded: DType = "number" if op.digits else "integer"
            new_col = Column(name=op.column, dtype=rounded if old in ("integer", "number") else old)
        elif isinstance(op, FillNullOp):
            need(op.column)
            for r in rows:
                if r.get(op.column) is None:
                    r[op.column] = op.value
            new_col = Column(name=op.column, dtype=dtype_of(op.column))
        else:
            need(*op.columns)
            for r in rows:
                parts = [r.get(c) for c in op.columns]
                text = op.separator.join("" if p is None else str(p) for p in parts)
                r[op.target] = text[:MAX_CELL_CHARS]
            new_col = Column(name=op.target, dtype="string")
        cols = with_columns(cols, [new_col])
        if len(cols) > MAX_COLUMNS:
            fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
    return TransformOutput(table=new_table(cols, rows), null_results=nulls)


# --- join -----------------------------------------------------------------------------------


class JoinInput(Strict):
    left: Table
    right: Table


class JoinConfig(Strict):
    on: list[ColName] | None = Field(default=None, max_length=10)
    left_on: list[ColName] | None = Field(default=None, max_length=10)
    right_on: list[ColName] | None = Field(default=None, max_length=10)
    how: Literal["inner", "left"] = "inner"
    suffix: str = Field(default="_right", min_length=1, max_length=20)

    @model_validator(mode="after")
    def _keys(self) -> JoinConfig:
        if self.on is None and (self.left_on is None or self.right_on is None):
            raise DataFreeError("give on, or both left_on and right_on")
        if self.on is not None and (self.left_on or self.right_on):
            raise DataFreeError("give on, or left_on/right_on, not both")
        if self.on is None and len(self.left_on or []) != len(self.right_on or []):
            raise DataFreeError("left_on and right_on must have the same length")
        if self.on is not None and not self.on:
            raise DataFreeError("on needs at least one column")
        return self


class JoinOutput(Strict):
    table: Table
    matched_left_rows: int
    unmatched_left_rows: int


def join_tables(ctx: PluginContext, inp: JoinInput, cfg: JoinConfig) -> JoinOutput:
    lk = cfg.on or cfg.left_on or []
    rk = cfg.on or cfg.right_on or []
    require_columns(inp.left, lk)
    require_columns(inp.right, rk)
    index: dict[tuple[Any, ...], list[dict[str, Scalar]]] = {}
    for r in inp.right.rows:
        vals = [r.get(c) for c in rk]
        if any(v is None for v in vals):
            continue
        index.setdefault(tuple(_key(v) for v in vals), []).append(r)
    taken = set(inp.left.names)
    right_cols: list[tuple[str, Column]] = []
    for c in inp.right.columns:
        if cfg.on is not None and c.name in rk:
            continue
        out = c.name if c.name not in taken else unique_name(c.name + cfg.suffix, taken)
        taken.add(out)
        right_cols.append((c.name, Column(name=out, dtype=c.dtype)))
    if len(inp.left.columns) + len(right_cols) > MAX_COLUMNS:
        fail("too_many_columns", f"the join would have more than {MAX_COLUMNS} columns")
    rows: list[dict[str, Scalar]] = []
    matched = unmatched = 0
    for left in inp.left.rows:
        vals = [left.get(c) for c in lk]
        hits = [] if any(v is None for v in vals) else index.get(tuple(_key(v) for v in vals), [])
        if hits:
            matched += 1
            check_rows(len(rows) + len(hits))
            for h in hits:
                row = dict(left)
                row.update({out.name: h.get(src) for src, out in right_cols})
                rows.append(row)
        else:
            unmatched += 1
            if cfg.how == "left":
                check_rows(len(rows) + 1)
                row = dict(left)
                row.update({out.name: None for _, out in right_cols})
                rows.append(row)
    cols = list(inp.left.columns) + [out for _, out in right_cols]
    return JoinOutput(
        table=new_table(cols, rows), matched_left_rows=matched, unmatched_left_rows=unmatched
    )


# --- unit normalisation ---------------------------------------------------------------------

_ISO_DUR = re.compile(
    r"^P(?:(\d+(?:\.\d+)?)W)?(?:(\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)
_CLOCK = re.compile(r"^(\d{1,4}):([0-5]\d)(?::([0-5]\d))?$")
_HUMAN_TOKEN = re.compile(
    r"(\d+(?:\.\d+)?)\s*(weeks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
    re.IGNORECASE,
)
_HUMAN_FILLER = re.compile(r"^[\s,]*(and[\s,]*)?$", re.IGNORECASE)
_UNIT_MIN = {"w": 10080.0, "d": 1440.0, "h": 60.0, "m": 1.0, "s": 1 / 60}
_DUR_OUT = {"seconds": 1 / 60, "minutes": 1.0, "hours": 60.0}


def _human_unit(word: str) -> str:
    w = word.lower()
    if w.startswith("w"):
        return "w"
    if w.startswith("d"):
        return "d"
    if w.startswith("h"):
        return "h"
    if w.startswith("s"):
        return "s"
    return "m"


def duration_minutes(v: Scalar, number_unit: str = "minutes") -> float:
    """'2h 15m', '1 day 3 hours', 'PT2H15M', '02:15' or a number (in `number_unit`)."""
    if is_num(v):
        return float(v) * _DUR_OUT[number_unit]
    if not isinstance(v, str) or not v.strip() or len(v) > 100:
        raise DataFreeError("not a duration")
    s = v.strip()
    m = _ISO_DUR.match(s)
    if m and s.upper() not in ("P", "PT"):
        w, d, h, mi, se = (float(x) if x else 0.0 for x in m.groups())
        return w * 10080 + d * 1440 + h * 60 + mi + se / 60
    m = _CLOCK.match(s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2)) + int(m.group(3) or 0) / 60
    f = to_float(s)
    if f is not None:
        return f * _DUR_OUT[number_unit]
    total, pos, found = 0.0, 0, False
    for tok in _HUMAN_TOKEN.finditer(s):
        if not _HUMAN_FILLER.match(s[pos : tok.start()]):
            raise DataFreeError("not a duration")
        total += float(tok.group(1)) * _UNIT_MIN[_human_unit(tok.group(2))]
        pos, found = tok.end(), True
    if not found or not _HUMAN_FILLER.match(s[pos:]):
        raise DataFreeError("not a duration")
    return total


_WEIGHT = {
    "mg": 0.001,
    "g": 1.0,
    "kg": 1000.0,
    "t": 1_000_000.0,
    "oz": 28.349523125,
    "lb": 453.59237,
    "lbs": 453.59237,
}
_LENGTH = {
    "mm": 0.001,
    "cm": 0.01,
    "m": 1.0,
    "km": 1000.0,
    "in": 0.0254,
    "ft": 0.3048,
    "yd": 0.9144,
    "mi": 1609.344,
}
_QTY = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*([A-Za-z]{1,3})$")


class CurrencyConv(Strict):
    kind: Literal["currency"]
    column: ColName
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    currency_column: ColName | None = None
    to: str = Field(pattern=r"^[A-Z]{3}$")
    target: ColName | None = None
    digits: int | None = Field(default=2, ge=0, le=12)

    @model_validator(mode="after")
    def _src(self) -> CurrencyConv:
        if (self.currency is None) == (self.currency_column is None):
            raise DataFreeError("give exactly one of currency or currency_column")
        return self


class DurationConv(Strict):
    kind: Literal["duration"]
    column: ColName
    to: Literal["seconds", "minutes", "hours"] = "minutes"
    number_unit: Literal["seconds", "minutes", "hours"] = "minutes"
    target: ColName | None = None
    digits: int | None = Field(default=4, ge=0, le=12)


class MeasureConv(Strict):
    kind: Literal["weight", "length"]
    column: ColName
    from_unit: str | None = Field(
        default=None, max_length=3, description="unit of bare numbers; strings may carry one"
    )
    to_unit: str = Field(max_length=3)
    target: ColName | None = None
    digits: int | None = Field(default=6, ge=0, le=12)


Conversion = Annotated[CurrencyConv | DurationConv | MeasureConv, Field(discriminator="kind")]


class UnitsInput(Strict):
    table: Table
    rates: dict[str, float] | None = Field(
        default=None,
        max_length=500,
        description="currency code -> value of one unit in a common base currency",
    )


class UnitsConfig(Strict):
    conversions: list[Conversion] = Field(min_length=1, max_length=50)
    on_error: Literal["fail", "null"] = "fail"


class UnitsOutput(Strict):
    table: Table
    converted: int
    failed: int
    issues: list[Issue]


def _measure(v: Scalar, conv: MeasureConv) -> float:
    table = _WEIGHT if conv.kind == "weight" else _LENGTH
    if conv.to_unit not in table:
        fail("unknown_unit", f"unknown {conv.kind} unit {conv.to_unit[:5]}")
    if is_num(v):
        if conv.from_unit is None:
            raise DataFreeError("a bare number needs from_unit")
        unit, qty = conv.from_unit, float(v)
    elif isinstance(v, str):
        m = _QTY.match(v.strip())
        if m:
            qty, unit = float(m.group(1)), m.group(2).lower()
        else:
            f = to_float(v)
            if f is None or conv.from_unit is None:
                raise DataFreeError(f"not a {conv.kind}")
            qty, unit = f, conv.from_unit
    else:
        raise DataFreeError(f"not a {conv.kind}")
    if unit not in table:
        raise DataFreeError("unknown unit")
    return qty * table[unit] / table[conv.to_unit]


def normalize_units(ctx: PluginContext, inp: UnitsInput, cfg: UnitsConfig) -> UnitsOutput:
    t = inp.table
    rows = [dict(r) for r in t.rows]
    cols = list(t.columns)
    rates = inp.rates or {}
    for code, rate in rates.items():
        if not re.fullmatch(r"[A-Z]{3}", code) or not (math.isfinite(rate) and rate > 0):
            fail("invalid_rates", "rates need 3-letter codes and positive finite values")
    converted = failed = 0
    issues: list[Issue] = []
    for conv in cfg.conversions:
        need = [conv.column] + (
            [conv.currency_column]
            if isinstance(conv, CurrencyConv) and conv.currency_column
            else []
        )
        require_columns(Table(columns=cols, rows=[]), need)
        target = conv.target or conv.column
        if isinstance(conv, CurrencyConv) and conv.to not in rates:
            fail("unknown_currency", f"no rate for {conv.to}")
        for i, r in enumerate(rows):
            v = r.get(conv.column)
            if v is None:
                r[target] = None
                continue
            try:
                if isinstance(conv, CurrencyConv):
                    src = conv.currency or r.get(conv.currency_column or "")
                    if not isinstance(src, str) or src.strip().upper() not in rates:
                        raise DataFreeError("unknown source currency")
                    amount = to_float(v)
                    if amount is None:
                        raise DataFreeError("not an amount")
                    res = amount * rates[src.strip().upper()] / rates[conv.to]
                elif isinstance(conv, DurationConv):
                    res = duration_minutes(v, conv.number_unit) / _DUR_OUT[conv.to]
                else:
                    res = _measure(v, conv)
            except ValueError as exc:
                reason = safe_reason(exc, "the value could not be converted")
                if cfg.on_error == "fail":
                    fail("conversion_failed", f"row {i} column {conv.column[:40]}: {reason}")
                failed += 1
                if len(issues) < 100:
                    issues.append(
                        Issue(
                            code="conversion_failed",
                            message=reason,
                            row_index=i,
                            column=conv.column,
                        )
                    )
                r[target] = None
                continue
            r[target] = round(res, conv.digits) if conv.digits is not None else res
            converted += 1
        cols = with_columns(cols, [Column(name=target, dtype="number")])
        if len(cols) > MAX_COLUMNS:
            fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
    return UnitsOutput(
        table=new_table(cols, rows), converted=converted, failed=failed, issues=issues
    )


# --- specs ----------------------------------------------------------------------------------


def plugins() -> list[Any]:
    T = Category.transformation
    return [
        make(
            plugin_id="data.table.filter",
            name="Filter rows",
            description="Keep rows matching a structured predicate tree (all/any/not over "
            "column conditions: eq, ne, lt, le, gt, ge, in, not_in, is_null, not_null, contains, "
            "startswith, endswith, guarded regex). No expression strings, no eval.",
            category=T,
            capabilities={"table.filter"},
            input_model=TableInput,
            config_model=FilterConfig,
            output_model=FilterOutput,
            handler=filter_rows,
            limits=TABLE,
            tests=("test_filter_rows",),
            tags={"table"},
        ),
        make(
            plugin_id="data.table.sort",
            name="Sort rows",
            description="Stable multi-key sort; per key ascending/descending and nulls "
            "first/last. Numbers sort before text, text before booleans.",
            category=T,
            capabilities={"table.sort"},
            input_model=TableInput,
            config_model=SortConfig,
            output_model=TableOutput,
            handler=sort_rows,
            limits=TABLE,
            tests=("test_sort_rows",),
            tags={"table"},
        ),
        make(
            plugin_id="data.table.aggregate",
            name="Group and aggregate",
            description="Group by columns (first-seen order) and compute count, "
            "count_distinct, sum, mean, median, min, max, first, last.",
            category=T,
            capabilities={"table.aggregate"},
            input_model=TableInput,
            config_model=AggregateConfig,
            output_model=TableOutput,
            handler=aggregate,
            limits=TABLE,
            tests=("test_aggregate",),
            tags={"table"},
        ),
        make(
            plugin_id="data.table.dedupe",
            name="Remove duplicate rows",
            description="Drop duplicate rows by key columns (default all), keeping the first or "
            "last occurrence; optional trim/casefold matching of text.",
            category=T,
            capabilities={"table.dedupe"},
            input_model=TableInput,
            config_model=DedupeConfig,
            output_model=DedupeOutput,
            handler=dedupe,
            limits=TABLE,
            tests=("test_dedupe_products",),
            tags={"table", "quality"},
        ),
        make(
            plugin_id="data.table.missing",
            name="Detect missing values",
            description="Count missing values per column (null or marker text such as NA, "
            "n/a, null, '-') and list incomplete rows.",
            category=T,
            capabilities={"table.detect.missing"},
            input_model=TableInput,
            config_model=MissingConfig,
            output_model=MissingOutput,
            handler=detect_missing,
            limits=TABLE_TO_SMALL,
            tests=("test_missing_values",),
            tags={"table", "quality"},
        ),
        make(
            plugin_id="data.table.transform",
            name="Transform columns",
            description="Structured column operations: arithmetic between columns/constants "
            "(+ - * / % min max), string case/trim, cast, round, fill nulls, concat.",
            category=T,
            capabilities={"table.transform.columns"},
            input_model=TableInput,
            config_model=TransformConfig,
            output_model=TransformOutput,
            handler=transform_columns,
            limits=TABLE,
            tests=("test_transform_columns",),
            tags={"table"},
        ),
        make(
            plugin_id="data.table.join",
            name="Join two tables",
            description="Inner or left hash join on key columns; right-side name clashes get a "
            "suffix; null keys never match; result bounded to 200,000 rows.",
            category=T,
            capabilities={"table.join"},
            input_model=JoinInput,
            config_model=JoinConfig,
            output_model=JoinOutput,
            handler=join_tables,
            limits=TABLE,
            tests=("test_join_tables",),
            tags={"table"},
        ),
        make(
            plugin_id="data.units.normalize",
            name="Normalise units",
            description="Convert currency (static rates table supplied as input, no lookups), "
            "durations ('2h 15m', 'PT2H15M', '02:15' -> seconds/minutes/hours), weight and "
            "length units.",
            category=T,
            capabilities={
                "table.normalize.units",
                "table.normalize.currency",
                "table.normalize.duration",
            },
            input_model=UnitsInput,
            config_model=UnitsConfig,
            output_model=UnitsOutput,
            handler=normalize_units,
            limits=TABLE,
            tests=("test_units_normalize",),
            tags={"table"},
        ),
    ]
