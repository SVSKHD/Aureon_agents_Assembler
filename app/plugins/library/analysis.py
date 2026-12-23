"""Analysis plugins: numeric comparison, statistical summary, ranking, weighted scoring,
percentages, threshold evaluation, time-series (OHLC) resampling and outlier detection.

All arithmetic is float64 (statistics/numpy); results are deterministic for the same input.
Money that must be exact (P/L, fees) stays in the Decimal code paths of the trading agents."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import Field, model_validator

from app.plugins.contract import Category, PluginContext, Strict
from app.plugins.library.common import (
    clean_number,
    fail,
    is_num,
    iso_z,
    make,
    new_table,
    require_columns,
    safe_reason,
    to_datetime,
    to_float,
    unique_name,
    with_columns,
)
from app.plugins.library.types import (
    MAX_COLUMNS,
    MAX_NAME_CHARS,
    TABLE,
    TABLE_TO_SMALL,
    Column,
    Scalar,
    Table,
    TableInput,
    TableOutput,
)

ColName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]
Digits = Annotated[int | None, Field(ge=0, le=12)]


def _add_cols(t: Table, cols: list[Column], new: list[Column]) -> list[Column]:
    out = with_columns(cols, new)
    if len(out) > MAX_COLUMNS:
        fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
    return out


def _nums(rows: list[dict[str, Scalar]], col: str) -> list[float | None]:
    return [float(v) if is_num(v) else None for v in (r.get(col) for r in rows)]


# --- numeric comparison ---------------------------------------------------------------------


class Comparison(Strict):
    left: ColName
    right: ColName | None = None
    baseline: float | None = None
    diff_name: ColName | None = None
    pct_name: ColName | None = None
    digits: Digits = 6

    @model_validator(mode="after")
    def _one(self) -> Comparison:
        if (self.right is None) == (self.baseline is None):
            raise ValueError("compare against exactly one of right (a column) or baseline")
        if self.baseline is not None and not math.isfinite(self.baseline):
            raise ValueError("baseline must be finite")
        return self


class CompareConfig(Strict):
    comparisons: list[Comparison] = Field(min_length=1, max_length=50)


def compare_numeric(ctx: PluginContext, inp: TableInput, cfg: CompareConfig) -> TableOutput:
    t = inp.table
    require_columns(t, [c for x in cfg.comparisons for c in (x.left, x.right) if c])
    rows = [dict(r) for r in t.rows]
    cols = list(t.columns)
    for c in cfg.comparisons:
        other = c.right or f"{c.baseline:g}"
        dn = c.diff_name or f"{c.left}_minus_{other}"[:MAX_NAME_CHARS]
        pn = c.pct_name or f"{c.left}_pct_vs_{other}"[:MAX_NAME_CHARS]
        for r in rows:
            a = to_float(r.get(c.left))
            b = c.baseline if c.right is None else to_float(r.get(c.right))
            if a is None or b is None:
                r[dn] = r[pn] = None
                continue
            r[dn] = clean_number(a - b, c.digits)
            r[pn] = None if b == 0 else clean_number((a - b) / abs(b) * 100, c.digits)
        cols = _add_cols(
            t, cols, [Column(name=dn, dtype="number"), Column(name=pn, dtype="number")]
        )
    return TableOutput(table=new_table(cols, rows))


# --- statistical summary --------------------------------------------------------------------


class StatsConfig(Strict):
    columns: list[ColName] | None = Field(
        default=None, max_length=MAX_COLUMNS, description="default: every numeric column"
    )


class ColumnStats(Strict):
    name: str
    count: int
    nulls: int
    non_numeric: int
    sum: float | None
    mean: float | None
    std: float | None = Field(description="sample standard deviation (ddof=1)")
    min: float | None
    q1: float | None
    median: float | None
    q3: float | None
    max: float | None


class StatsOutput(Strict):
    row_count: int
    columns: list[ColumnStats]


def stats_summary(ctx: PluginContext, inp: TableInput, cfg: StatsConfig) -> StatsOutput:
    t = inp.table
    if cfg.columns is not None:
        require_columns(t, cfg.columns)
        names = cfg.columns
    else:
        names = [
            c.name
            for c in t.columns
            if c.dtype in ("integer", "number")
            or (c.dtype == "unknown" and any(is_num(r.get(c.name)) for r in t.rows))
        ]
    out = []
    for n in names:
        vals = [r.get(n) for r in t.rows]
        nums = [float(v) for v in vals if is_num(v)]
        nulls = sum(1 for v in vals if v is None)
        non_numeric = len(vals) - len(nums) - nulls
        if nums:
            arr = np.asarray(nums, dtype=float)
            q1, med, q3 = (float(x) for x in np.percentile(arr, [25, 50, 75]))
            stats = ColumnStats(
                name=n,
                count=len(nums),
                nulls=nulls,
                non_numeric=non_numeric,
                sum=math.fsum(nums),
                mean=math.fsum(nums) / len(nums),
                std=float(np.std(arr, ddof=1)) if len(nums) > 1 else None,
                min=float(arr.min()),
                q1=q1,
                median=med,
                q3=q3,
                max=float(arr.max()),
            )
        else:
            stats = ColumnStats(
                name=n,
                count=0,
                nulls=nulls,
                non_numeric=non_numeric,
                sum=None,
                mean=None,
                std=None,
                min=None,
                q1=None,
                median=None,
                q3=None,
                max=None,
            )
        out.append(stats)
    return StatsOutput(row_count=len(t.rows), columns=out)


# --- ranking --------------------------------------------------------------------------------


class RankConfig(Strict):
    column: ColName
    descending: bool = True
    method: Literal["dense", "ordinal", "min"] = Field(
        default="dense",
        description="dense: 1,2,2,3; min (competition): 1,2,2,4; ordinal: 1,2,3,4 by row order",
    )
    group_by: list[ColName] = Field(default_factory=list, max_length=10)
    target: ColName = "rank"


def _ranks(values: list[tuple[int, float]], descending: bool, method: str) -> dict[int, int]:
    ordered = sorted(values, key=lambda iv: (-iv[1] if descending else iv[1], iv[0]))
    out: dict[int, int] = {}
    prev: float | None = None
    dense = 0
    rank = 0
    for pos, (i, v) in enumerate(ordered, start=1):
        if prev is None or v != prev:
            dense += 1
            rank = pos
            prev = v
        out[i] = pos if method == "ordinal" else dense if method == "dense" else rank
    return out


def rank_rows(ctx: PluginContext, inp: TableInput, cfg: RankConfig) -> TableOutput:
    t = inp.table
    require_columns(t, [cfg.column, *cfg.group_by])
    groups: dict[tuple[Any, ...], list[tuple[int, float]]] = {}
    for i, r in enumerate(t.rows):
        v = to_float(r.get(cfg.column))
        if v is None:
            continue
        key = tuple((type(r.get(g)).__name__, r.get(g)) for g in cfg.group_by)
        groups.setdefault(key, []).append((i, v))
    ranks: dict[int, int] = {}
    for vals in groups.values():
        ranks.update(_ranks(vals, cfg.descending, cfg.method))
    rows = [{**r, cfg.target: ranks.get(i)} for i, r in enumerate(t.rows)]
    cols = _add_cols(t, list(t.columns), [Column(name=cfg.target, dtype="integer")])
    return TableOutput(table=new_table(cols, rows))


# --- weighted scoring -----------------------------------------------------------------------


class Criterion(Strict):
    column: ColName
    weight: float = Field(gt=0, le=1_000_000)
    direction: Literal["higher_better", "lower_better"] = "higher_better"


class ScoreConfig(Strict):
    criteria: list[Criterion] = Field(min_length=1, max_length=50)
    normalize: Literal["minmax", "zscore"] = "minmax"
    missing: Literal["worst", "skip"] = Field(
        default="worst", description="worst: the lowest normalised value; skip: re-weight"
    )
    target: ColName = "score"
    rank_target: ColName | None = "score_rank"
    include_components: bool = False
    digits: Digits = 6


def _normalize(vals: list[float | None], method: str) -> list[float | None]:
    present = [v for v in vals if v is not None]
    if not present:
        return [None] * len(vals)
    if method == "minmax":
        lo, hi = min(present), max(present)
        return [None if v is None else (0.5 if hi == lo else (v - lo) / (hi - lo)) for v in vals]
    mean = math.fsum(present) / len(present)
    sd = math.sqrt(math.fsum((v - mean) ** 2 for v in present) / len(present))
    return [None if v is None else (0.0 if sd == 0 else (v - mean) / sd) for v in vals]


def weighted_score(ctx: PluginContext, inp: TableInput, cfg: ScoreConfig) -> TableOutput:
    t = inp.table
    require_columns(t, [c.column for c in cfg.criteria])
    comps: list[list[float | None]] = []
    for c in cfg.criteria:
        raw = [to_float(r.get(c.column)) for r in t.rows]
        if c.direction == "lower_better":
            raw = [None if v is None else -v for v in raw]
        norm = _normalize(raw, cfg.normalize)
        if cfg.missing == "worst":
            present = [v for v in norm if v is not None]
            worst = min(present) if present else 0.0
            norm = [worst if v is None else v for v in norm]
        comps.append(norm)
    total_w = math.fsum(c.weight for c in cfg.criteria)
    rows: list[dict[str, Scalar]] = []
    scores: list[tuple[int, float]] = []
    for i, r in enumerate(t.rows):
        num = den = 0.0
        for c, comp in zip(cfg.criteria, comps, strict=True):
            v = comp[i]
            if v is not None:
                num += c.weight * v
                den += c.weight
        score = (
            None
            if den == 0
            else clean_number(num / (den if cfg.missing == "skip" else total_w), cfg.digits)
        )
        row = dict(r)
        row[cfg.target] = score
        if cfg.include_components:
            for c, comp in zip(cfg.criteria, comps, strict=True):
                row[f"{c.column}_norm"[:MAX_NAME_CHARS]] = clean_number(comp[i], cfg.digits)
        rows.append(row)
        if score is not None:
            scores.append((i, float(score)))
    new = [Column(name=cfg.target, dtype="number")]
    if cfg.include_components:
        new += [
            Column(name=f"{c.column}_norm"[:MAX_NAME_CHARS], dtype="number") for c in cfg.criteria
        ]
    if cfg.rank_target:
        ranks = _ranks(scores, True, "min")
        for i, row in enumerate(rows):
            row[cfg.rank_target] = ranks.get(i)
        new.append(Column(name=cfg.rank_target, dtype="integer"))
    return TableOutput(table=new_table(_add_cols(t, list(t.columns), new), rows))


# --- percentages ----------------------------------------------------------------------------


class ShareOp(Strict):
    kind: Literal["share_of_total"]
    column: ColName
    target: ColName
    group_by: list[ColName] = Field(default_factory=list, max_length=10)


class RatioOp(Strict):
    kind: Literal["ratio"]
    numerator: ColName
    denominator: ColName
    target: ColName


class ChangeOp(Strict):
    kind: Literal["change"]
    column: ColName
    target: ColName
    group_by: list[ColName] = Field(default_factory=list, max_length=10)


class ApplyPercentOp(Strict):
    kind: Literal["apply_percent"]
    column: ColName
    percent: float | None = None
    percent_column: ColName | None = None
    target: ColName

    @model_validator(mode="after")
    def _one(self) -> ApplyPercentOp:
        if (self.percent is None) == (self.percent_column is None):
            raise ValueError("give exactly one of percent or percent_column")
        return self


PercentOp = Annotated[ShareOp | RatioOp | ChangeOp | ApplyPercentOp, Field(discriminator="kind")]


class PercentConfig(Strict):
    ops: list[PercentOp] = Field(min_length=1, max_length=50)
    digits: Digits = 4


def _gkey(r: dict[str, Scalar], cols: list[str]) -> tuple[Any, ...]:
    return tuple((type(r.get(g)).__name__, r.get(g)) for g in cols)


def percentages(ctx: PluginContext, inp: TableInput, cfg: PercentConfig) -> TableOutput:
    t = inp.table
    rows = [dict(r) for r in t.rows]
    cols = list(t.columns)
    d = cfg.digits
    for op in cfg.ops:
        need = {
            ShareOp: lambda o: [o.column, *o.group_by],
            RatioOp: lambda o: [o.numerator, o.denominator],
            ChangeOp: lambda o: [o.column, *o.group_by],
            ApplyPercentOp: lambda o: [o.column, *([o.percent_column] if o.percent_column else [])],
        }[type(op)](op)
        require_columns(Table(columns=cols, rows=[]), need)
        if isinstance(op, ShareOp):
            totals: dict[tuple[Any, ...], float] = {}
            for r in rows:
                v = to_float(r.get(op.column))
                if v is not None:
                    k = _gkey(r, op.group_by)
                    totals[k] = totals.get(k, 0.0) + v
            for r in rows:
                v, tot = to_float(r.get(op.column)), totals.get(_gkey(r, op.group_by))
                r[op.target] = None if v is None or not tot else clean_number(v / tot * 100, d)
        elif isinstance(op, RatioOp):
            for r in rows:
                a, b = to_float(r.get(op.numerator)), to_float(r.get(op.denominator))
                r[op.target] = None if a is None or not b else clean_number(a / b * 100, d)
        elif isinstance(op, ChangeOp):
            prev: dict[tuple[Any, ...], float | None] = {}
            for r in rows:
                k = _gkey(r, op.group_by)
                v, p = to_float(r.get(op.column)), prev.get(k)
                r[op.target] = (
                    None if v is None or not p else clean_number((v - p) / abs(p) * 100, d)
                )
                if v is not None:
                    prev[k] = v
        else:
            for r in rows:
                v = to_float(r.get(op.column))
                pct = (
                    op.percent if op.percent_column is None else to_float(r.get(op.percent_column))
                )
                r[op.target] = None if v is None or pct is None else clean_number(v * pct / 100, d)
        cols = _add_cols(t, cols, [Column(name=op.target, dtype="number")])
    return TableOutput(table=new_table(cols, rows))


# --- thresholds -----------------------------------------------------------------------------


class ThresholdRule(Strict):
    name: ColName
    column: ColName
    op: Literal["gt", "ge", "lt", "le", "eq", "ne", "between", "outside"]
    value: float
    value2: float | None = None
    missing: Literal["fail", "pass"] = "fail"

    @model_validator(mode="after")
    def _range(self) -> ThresholdRule:
        if (self.op in ("between", "outside")) != (self.value2 is not None):
            raise ValueError("between/outside need value2 (and only they take it)")
        if self.value2 is not None and self.value2 < self.value:
            raise ValueError("value2 must be >= value")
        return self


class ThresholdConfig(Strict):
    rules: list[ThresholdRule] = Field(min_length=1, max_length=100)
    all_pass_column: ColName | None = "all_pass"  # noqa: S105 - a column name


class RuleSummary(Strict):
    name: str
    passed: int
    failed: int


class ThresholdOutput(Strict):
    table: Table
    rules: list[RuleSummary]
    rows_all_pass: int


def _check(rule: ThresholdRule, v: float) -> bool:
    a, b = rule.value, rule.value2
    return {
        "gt": lambda: v > a,
        "ge": lambda: v >= a,
        "lt": lambda: v < a,
        "le": lambda: v <= a,
        "eq": lambda: v == a,
        "ne": lambda: v != a,
        "between": lambda: a <= v <= (b if b is not None else a),
        "outside": lambda: v < a or v > (b if b is not None else a),
    }[rule.op]()


def thresholds(ctx: PluginContext, inp: TableInput, cfg: ThresholdConfig) -> ThresholdOutput:
    t = inp.table
    require_columns(t, [r.column for r in cfg.rules])
    names = [r.name for r in cfg.rules] + ([cfg.all_pass_column] if cfg.all_pass_column else [])
    if len(set(names)) != len(names):
        fail("duplicate_column", "rule names must be unique")
    rows = [dict(r) for r in t.rows]
    counts = {r.name: [0, 0] for r in cfg.rules}
    all_ok = 0
    for row in rows:
        ok_all = True
        for rule in cfg.rules:
            v = to_float(row.get(rule.column))
            ok = (rule.missing == "pass") if v is None else _check(rule, v)
            row[rule.name] = ok
            counts[rule.name][0 if ok else 1] += 1
            ok_all = ok_all and ok
        if cfg.all_pass_column:
            row[cfg.all_pass_column] = ok_all
        all_ok += ok_all
    cols = _add_cols(t, list(t.columns), [Column(name=n, dtype="boolean") for n in names])
    return ThresholdOutput(
        table=new_table(cols, rows),
        rules=[RuleSummary(name=n, passed=p, failed=f) for n, (p, f) in counts.items()],
        rows_all_pass=all_ok,
    )


# --- time-series resampling -----------------------------------------------------------------

_INTERVAL = re.compile(r"^(\d{1,5})(s|m|h|d|w)$")
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_WEEK_ORIGIN = datetime(1970, 1, 5, tzinfo=UTC)  # a Monday: weekly buckets start on Monday
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ResampleAgg = Literal["first", "last", "min", "max", "sum", "mean", "count"]


class OhlcColumns(Strict):
    open: ColName = "open"
    high: ColName = "high"
    low: ColName = "low"
    close: ColName = "close"
    volume: ColName | None = "volume"


class ResampleConfig(Strict):
    time_column: ColName = "ts"
    interval: str = Field(pattern=_INTERVAL.pattern, description="e.g. 5m, 1h, 4h, 1d, 1w")
    ohlc: OhlcColumns | None = Field(
        default=None, description="OHLC preset: open=first high=max low=min close=last volume=sum"
    )
    aggregations: dict[ColName, ResampleAgg] = Field(default_factory=dict, max_length=200)
    count_column: ColName | None = None


def resample(ctx: PluginContext, inp: TableInput, cfg: ResampleConfig) -> TableOutput:
    t = inp.table
    m = _INTERVAL.match(cfg.interval)
    if not m or int(m.group(1)) == 0:
        fail("invalid_interval", "interval must be a positive count of s, m, h, d or w")
    step = int(m.group(1)) * _SECONDS[m.group(2)]
    origin = _WEEK_ORIGIN if m.group(2) == "w" else _EPOCH
    aggs: dict[str, str] = {}
    if cfg.ohlc:
        o = cfg.ohlc
        aggs.update({o.open: "first", o.high: "max", o.low: "min", o.close: "last"})
        if o.volume and o.volume in t.names:
            aggs[o.volume] = "sum"
    aggs.update(cfg.aggregations)
    if not aggs:
        fail("invalid_config", "nothing to aggregate (give ohlc or aggregations)")
    if cfg.time_column in aggs:
        fail("invalid_config", "the time column cannot be aggregated")
    require_columns(t, [cfg.time_column, *aggs])
    stamped: list[tuple[datetime, int, dict[str, Scalar]]] = []
    for i, r in enumerate(t.rows):
        try:
            ts = to_datetime(r.get(cfg.time_column))
        except ValueError as exc:
            fail("bad_timestamp", f"row {i}: {safe_reason(exc, 'unreadable timestamp')}")
        if ts is None:
            fail("bad_timestamp", f"row {i}: missing timestamp")
        stamped.append((ts, i, r))
    stamped.sort(key=lambda x: (x[0], x[1]))
    buckets: dict[int, list[dict[str, Scalar]]] = {}
    for ts, _, r in stamped:
        k = int((ts - origin).total_seconds() // step)
        buckets.setdefault(k, []).append(r)
    rows: list[dict[str, Scalar]] = []
    for k, members in buckets.items():
        row: dict[str, Scalar] = {cfg.time_column: iso_z(origin + timedelta(seconds=k * step))}
        for col, op in aggs.items():
            vals = [x.get(col) for x in members if x.get(col) is not None]
            if op == "count":
                row[col] = len(vals)
            elif op in ("first", "last"):
                row[col] = (vals[0] if op == "first" else vals[-1]) if vals else None
            else:
                nums = [float(v) for v in vals if is_num(v)]
                if len(nums) != len(vals):
                    fail("not_numeric", f"{op} of {col[:40]} needs numeric values")
                if not nums:
                    row[col] = None
                elif op == "sum":
                    row[col] = math.fsum(nums)
                elif op == "mean":
                    row[col] = math.fsum(nums) / len(nums)
                else:
                    row[col] = min(nums) if op == "min" else max(nums)
        if cfg.count_column:
            row[cfg.count_column] = len(members)
        rows.append(row)
    cols = [Column(name=cfg.time_column, dtype="datetime")]
    for col, op in aggs.items():
        cols.append(
            Column(
                name=col,
                dtype="integer"
                if op == "count"
                else t.dtype(col)
                if op in ("first", "last")
                else "number",
            )
        )
    if cfg.count_column:
        taken = {c.name for c in cols}
        if cfg.count_column in taken:
            fail("duplicate_column", "count_column clashes with another column")
        cols.append(Column(name=cfg.count_column, dtype="integer"))
    return TableOutput(table=new_table(cols, rows))


# --- outliers -------------------------------------------------------------------------------


class OutlierConfig(Strict):
    columns: list[ColName] = Field(min_length=1, max_length=50)
    method: Literal["iqr", "zscore"] = "iqr"
    k: float = Field(default=1.5, gt=0, le=100, description="IQR multiplier")
    z: float = Field(default=3.0, gt=0, le=100, description="|z| threshold (population std)")
    flag_suffix: str = Field(default="_outlier", min_length=1, max_length=30)


class OutlierSummary(Strict):
    column: str
    method: str
    lower: float | None
    upper: float | None
    count: int
    row_indexes: list[int]


class OutlierOutput(Strict):
    table: Table
    summary: list[OutlierSummary]


def outliers(ctx: PluginContext, inp: TableInput, cfg: OutlierConfig) -> OutlierOutput:
    t = inp.table
    require_columns(t, cfg.columns)
    rows = [dict(r) for r in t.rows]
    taken = set(t.names)
    new_cols: list[Column] = []
    summary = []
    for col in cfg.columns:
        vals = _nums(rows, col)
        present = np.asarray([v for v in vals if v is not None], dtype=float)
        lo = hi = None
        if present.size:
            if cfg.method == "iqr":
                q1, q3 = (float(x) for x in np.percentile(present, [25, 75]))
                lo, hi = q1 - cfg.k * (q3 - q1), q3 + cfg.k * (q3 - q1)
            else:
                mean, sd = float(present.mean()), float(present.std(ddof=0))
                if sd > 0:
                    lo, hi = mean - cfg.z * sd, mean + cfg.z * sd
        flag = unique_name(f"{col}{cfg.flag_suffix}"[:MAX_NAME_CHARS], taken)
        idx = []
        for i, (r, v) in enumerate(zip(rows, vals, strict=True)):
            out = v is not None and lo is not None and hi is not None and (v < lo or v > hi)
            r[flag] = None if v is None else out
            if out:
                idx.append(i)
        new_cols.append(Column(name=flag, dtype="boolean"))
        summary.append(
            OutlierSummary(
                column=col,
                method=cfg.method,
                lower=lo,
                upper=hi,
                count=len(idx),
                row_indexes=idx[:1000],
            )
        )
    return OutlierOutput(
        table=new_table(_add_cols(t, list(t.columns), new_cols), rows), summary=summary
    )


# --- specs ----------------------------------------------------------------------------------

_NUMPY = (("numpy", ">=2.0,<3"),)


def plugins() -> list[Any]:
    A = Category.analysis
    return [
        make(
            plugin_id="analysis.compare.numeric",
            name="Compare numbers",
            description="Difference and percentage difference between two columns, or "
            "between a column and a fixed baseline (pct is null when the reference is 0).",
            category=A,
            capabilities={"analysis.compare.numeric"},
            input_model=TableInput,
            config_model=CompareConfig,
            output_model=TableOutput,
            handler=compare_numeric,
            limits=TABLE,
            tests=("test_compare_numeric",),
            tags={"table"},
        ),
        make(
            plugin_id="analysis.stats.summary",
            name="Statistical summary",
            description="Per numeric column: count, nulls, sum, mean, sample std, min, "
            "quartiles (linear interpolation), median, max.",
            category=A,
            capabilities={"analysis.stats.summary"},
            input_model=TableInput,
            config_model=StatsConfig,
            output_model=StatsOutput,
            handler=stats_summary,
            limits=TABLE_TO_SMALL,
            tests=("test_stats_summary",),
            deps=_NUMPY,
            tags={"table"},
        ),
        make(
            plugin_id="analysis.rank",
            name="Rank rows",
            description="Rank rows by a numeric column (dense, competition 'min' or ordinal; "
            "ascending or descending; optional groups). Ties broken by row order for ordinal.",
            category=A,
            capabilities={"analysis.rank"},
            input_model=TableInput,
            config_model=RankConfig,
            output_model=TableOutput,
            handler=rank_rows,
            limits=TABLE,
            tests=("test_rank_rows",),
            tags={"table"},
        ),
        make(
            plugin_id="analysis.score.weighted",
            name="Weighted scoring",
            description="Score rows on weighted criteria: min-max or z-score normalisation, "
            "higher/lower-is-better per criterion, missing values worst or re-weighted; adds "
            "a score and a rank.",
            category=A,
            capabilities={"analysis.score.weighted", "analysis.rank"},
            input_model=TableInput,
            config_model=ScoreConfig,
            output_model=TableOutput,
            handler=weighted_score,
            limits=TABLE,
            tests=("test_weighted_score",),
            tags={"table"},
        ),
        make(
            plugin_id="analysis.percent",
            name="Percentage calculations",
            description="Share of total (optionally per group), ratio as percent, "
            "row-over-row percent change (optionally per group) and applying a percentage.",
            category=A,
            capabilities={"analysis.percent"},
            input_model=TableInput,
            config_model=PercentConfig,
            output_model=TableOutput,
            handler=percentages,
            limits=TABLE,
            tests=("test_percentages",),
            tags={"table"},
        ),
        make(
            plugin_id="analysis.threshold",
            name="Evaluate thresholds",
            description="Structured threshold rules (gt, ge, lt, le, eq, ne, between, "
            "outside) -> one boolean flag column per rule, an all-pass flag and pass/fail "
            "counts.",
            category=A,
            capabilities={"analysis.threshold"},
            input_model=TableInput,
            config_model=ThresholdConfig,
            output_model=ThresholdOutput,
            handler=thresholds,
            limits=TABLE,
            tests=("test_thresholds",),
            tags={"table", "quality"},
        ),
        make(
            plugin_id="analysis.timeseries.resample",
            name="Resample time series",
            description="Bucket rows into fixed UTC intervals (s, m, h, d; weeks start "
            "Monday) and aggregate: OHLC preset (open first, high max, low min, close last, "
            "volume sum) and/or first, last, min, max, sum, mean, count per column.",
            category=A,
            capabilities={"analysis.timeseries.resample", "analysis.ohlc.resample"},
            input_model=TableInput,
            config_model=ResampleConfig,
            output_model=TableOutput,
            handler=resample,
            limits=TABLE,
            tests=("test_resample_ohlc",),
            tags={"table", "time"},
        ),
        make(
            plugin_id="analysis.outliers",
            name="Detect outliers",
            description="Flag outliers per numeric column with the IQR rule (k x IQR beyond "
            "the quartiles) or z-score (population std); returns bounds and row indexes.",
            category=A,
            capabilities={"analysis.outliers"},
            input_model=TableInput,
            config_model=OutlierConfig,
            output_model=OutlierOutput,
            handler=outliers,
            limits=TABLE,
            tests=("test_outliers",),
            deps=_NUMPY,
            tags={"table", "quality"},
        ),
    ]
