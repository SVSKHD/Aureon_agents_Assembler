"""Research adapters: the canonical indicator and strategy code exposed as plugins.

Nothing is reimplemented here. `research.indicators.compute` parses specs with
`app.agents.research.indicators.parse_spec` and computes them with `compute_spec` (the same path
as GET /api/trading/indicators/compute and the screener); candles go through `indicators.frame`.
`research.strategy.signals` calls the function registered in
`app.agents.research.strategies.REGISTRY`. Both are pure functions of a candle frame (no DB), so
they run in-process. `research.ohlc.validate` is new: data-quality checks on candles before any
of the above runs (the MT5 1970 timestamps would fail `implausible_timestamp`)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Annotated, Any, Literal

import pandas as pd
from pydantic import Field

from app.agents.research import indicators, strategies
from app.plugins.contract import Category, PluginContext, Strict
from app.plugins.library.common import (
    fail,
    is_num,
    iso_z,
    make,
    new_table,
    require_columns,
    safe_reason,
    to_datetime,
    to_float,
    zone,
)
from app.plugins.library.types import (
    MAX_NAME_CHARS,
    TABLE,
    TABLE_TO_SMALL,
    Column,
    Issue,
    Scalar,
    Table,
)

ColName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]
_PANDAS = (("pandas", ">=2.2,<4"), ("numpy", ">=2.0,<3"))


class CandleColumns(Strict):
    ts: ColName = "ts"
    open: ColName = "open"
    high: ColName = "high"
    low: ColName = "low"
    close: ColName = "close"
    volume: ColName | None = "volume"


class CandlesInput(Strict):
    candles: Table


@dataclass(frozen=True, slots=True)
class _Row:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


def candle_frame(t: Table, c: CandleColumns) -> pd.DataFrame:
    """Candles -> the float frame `indicators.frame` builds (UTC index, strictly increasing)."""
    require_columns(t, [c.ts, c.open, c.high, c.low, c.close, *([c.volume] if c.volume else [])])
    rows: list[_Row] = []
    prev: datetime | None = None
    for i, r in enumerate(t.rows):
        try:
            ts = to_datetime(r.get(c.ts))
        except ValueError as exc:
            fail("bad_timestamp", f"row {i}: {safe_reason(exc, 'unreadable timestamp')}")
        if ts is None:
            fail("bad_timestamp", f"row {i}: missing timestamp")
        if prev is not None and ts <= prev:
            fail("unsorted_candles", f"row {i}: timestamps must strictly increase")
        prev = ts
        vals = [to_float(r.get(x)) for x in (c.open, c.high, c.low, c.close)]
        if any(v is None for v in vals):
            fail("bad_candle", f"row {i}: missing price")
        vol = to_float(r.get(c.volume)) if c.volume else 0.0
        o, h, lo, cl = (float(v) for v in vals if v is not None)
        rows.append(_Row(ts.astimezone(UTC), o, h, lo, cl, vol or 0.0))
    return indicators.frame(rows)


def _cell(v: Any) -> Scalar:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    f = float(v)
    return f if math.isfinite(f) else None


def _ts_strings(df: pd.DataFrame) -> list[str]:
    return [iso_z(ts.to_pydatetime()) for ts in df.index]


# --- indicators -----------------------------------------------------------------------------

Spec = Annotated[str, Field(min_length=2, max_length=40, pattern=r"^[a-z]+(:[0-9.]+)*$")]


class IndicatorsConfig(Strict):
    specs: list[Spec] = Field(
        min_length=1,
        max_length=20,
        description="ema:9, sma:50, rsi:14, atr:14, adx:14, macd:12:26:9, bb:20:2, vwap",
    )
    vwap_tz: str = Field(default="UTC", max_length=64)
    columns: CandleColumns = Field(default_factory=CandleColumns)


class IndicatorsOutput(Strict):
    table: Table
    specs: list[str]


def compute_indicators(
    ctx: PluginContext, inp: CandlesInput, cfg: IndicatorsConfig
) -> IndicatorsOutput:
    zone(cfg.vwap_tz)
    specs = []
    for n, raw in enumerate(cfg.specs):
        try:
            specs.append(indicators.parse_spec(raw))
        except indicators.SpecError:  # its text echoes the spec: index only
            fail("invalid_spec", f"specs[{n}] is not a valid indicator spec")
    if len({s.name for s in specs}) != len(specs):
        fail("invalid_spec", "duplicate indicator spec")
    df = candle_frame(inp.candles, cfg.columns)
    out: dict[str, list[Scalar]] = {"ts": list(_ts_strings(df))}
    names = ["ts"]
    for s in specs:
        frame = indicators.compute_spec(df, s, cfg.vwap_tz)
        for col in frame.columns:
            name = s.name if list(frame.columns) == ["value"] else f"{s.name}.{col}"
            out[name] = [_cell(v) for v in frame[col].tolist()]
            names.append(name)
    rows = [{n: out[n][i] for n in names} for i in range(len(df))]
    cols = [Column(name="ts", dtype="datetime")] + [
        Column(name=n, dtype="number") for n in names[1:]
    ]
    return IndicatorsOutput(table=new_table(cols, rows), specs=[s.name for s in specs])


class StructureConfig(Strict):
    k: int = Field(default=3, ge=1, le=50)
    columns: CandleColumns = Field(default_factory=CandleColumns)


def market_structure(
    ctx: PluginContext, inp: CandlesInput, cfg: StructureConfig
) -> IndicatorsOutput:
    df = candle_frame(inp.candles, cfg.columns)
    fr = indicators.structure(df, cfg.k)
    ts = _ts_strings(df)
    rows: list[dict[str, Scalar]] = [
        {
            "ts": ts[i],
            "swing_high": _cell(fr["swing_high"].iloc[i]),
            "swing_low": _cell(fr["swing_low"].iloc[i]),
            "trend": fr["trend"].iloc[i],
        }
        for i in range(len(df))
    ]
    cols = [
        Column(name="ts", dtype="datetime"),
        Column(name="swing_high", dtype="number"),
        Column(name="swing_low", dtype="number"),
        Column(name="trend", dtype="string"),
    ]
    return IndicatorsOutput(table=new_table(cols, rows), specs=[f"structure:{cfg.k}"])


# --- OHLC validation ------------------------------------------------------------------------


class OhlcValidateConfig(Strict):
    columns: CandleColumns = Field(default_factory=CandleColumns)
    interval_seconds: int | None = Field(
        default=None, ge=1, le=31 * 86400, description="bar size, enables gap detection"
    )
    allow_zero_volume: bool = True
    gaps_are_errors: bool = False
    min_date: date = date(1990, 1, 1)
    max_date: date = date(2100, 1, 1)
    max_issues: int = Field(default=1000, ge=1, le=10_000)


class Gap(Strict):
    after: str
    before: str
    missing_bars: int


class OhlcValidateOutput(Strict):
    valid: bool
    candle_count: int
    issue_count: int
    counts: dict[str, int]
    issues: list[Issue]
    gaps: list[Gap]
    first_ts: str | None
    last_ts: str | None


def validate_ohlc(
    ctx: PluginContext, inp: CandlesInput, cfg: OhlcValidateConfig
) -> OhlcValidateOutput:
    t, c = inp.candles, cfg.columns
    require_columns(t, [c.ts, c.open, c.high, c.low, c.close, *([c.volume] if c.volume else [])])
    lo_dt = datetime.combine(cfg.min_date, time(), UTC)
    hi_dt = datetime.combine(cfg.max_date, time(), UTC)
    counts: dict[str, int] = {}
    issues: list[Issue] = []
    gaps: list[Gap] = []
    stamps: list[datetime] = []

    def add(code: str, i: int, msg: str, col: str | None = None) -> None:
        counts[code] = counts.get(code, 0) + 1
        if len(issues) < cfg.max_issues:
            issues.append(Issue(code=code, message=msg, row_index=i, column=col))

    prev: datetime | None = None
    for i, r in enumerate(t.rows):
        ts: datetime | None = None
        try:
            ts = to_datetime(
                r.get(c.ts), lo=datetime(1, 1, 1, tzinfo=UTC), hi=datetime(9999, 1, 1, tzinfo=UTC)
            )
        except ValueError:
            add("bad_timestamp", i, "timestamp is not readable", c.ts)
        else:
            if ts is None:
                add("bad_timestamp", i, "missing timestamp", c.ts)
        if ts is not None:
            if not lo_dt <= ts <= hi_dt:
                add(
                    "implausible_timestamp",
                    i,
                    "timestamp outside the plausible window (wrong epoch unit?)",
                    c.ts,
                )
            if prev is not None:
                if ts == prev:
                    add("duplicate_ts", i, "same timestamp as the previous candle", c.ts)
                elif ts < prev:
                    add("non_monotonic_ts", i, "timestamp earlier than the previous candle", c.ts)
                elif cfg.interval_seconds:
                    delta = (ts - prev).total_seconds()
                    missing = int(delta // cfg.interval_seconds) - 1
                    if missing > 0:
                        counts["gap"] = counts.get("gap", 0) + 1
                        if len(gaps) < cfg.max_issues:
                            gaps.append(
                                Gap(after=iso_z(prev), before=iso_z(ts), missing_bars=missing)
                            )
            prev = ts if prev is None or ts > prev else prev
            stamps.append(ts)
        o, h, lo, cl = (r.get(x) for x in (c.open, c.high, c.low, c.close))
        if not all(is_num(v) for v in (o, h, lo, cl)):
            add("missing_price", i, "open/high/low/close must all be numbers")
        else:
            o, h, lo, cl = float(o), float(h), float(lo), float(cl)  # type: ignore[arg-type]
            if min(o, h, lo, cl) <= 0:
                add("nonpositive_price", i, "prices must be positive")
            if h < lo:
                add("high_below_low", i, "high is below low")
            if h < max(o, cl):
                add("high_below_body", i, "high is below open/close", c.high)
            if lo > min(o, cl):
                add("low_above_body", i, "low is above open/close", c.low)
        if c.volume:
            v = r.get(c.volume)
            if v is not None and not is_num(v):
                add("bad_volume", i, "volume is not a number", c.volume)
            elif is_num(v) and v < 0:
                add("negative_volume", i, "volume is negative", c.volume)
            elif is_num(v) and v == 0 and not cfg.allow_zero_volume:
                add("zero_volume", i, "volume is zero", c.volume)
    errors = sum(n for k, n in counts.items() if k != "gap" or cfg.gaps_are_errors)
    return OhlcValidateOutput(
        valid=errors == 0,
        candle_count=len(t.rows),
        issue_count=sum(counts.values()),
        counts=dict(sorted(counts.items())),
        issues=issues,
        gaps=gaps,
        first_ts=iso_z(min(stamps)) if stamps else None,
        last_ts=iso_z(max(stamps)) if stamps else None,
    )


# --- strategy signals -----------------------------------------------------------------------


class StrategyConfig(Strict):
    strategy: Literal["ema_cross", "ema_pullback"]
    params: dict[Annotated[str, Field(pattern=r"^[a-z_]{1,32}$")], int] = Field(
        default_factory=dict, max_length=20
    )
    columns: CandleColumns = Field(default_factory=CandleColumns)


class Signal(Strict):
    ts: str
    side: Literal["BUY", "SELL"]


class StrategyOutput(Strict):
    table: Table
    signals: list[Signal]
    buy_count: int
    sell_count: int


def strategy_signals(ctx: PluginContext, inp: CandlesInput, cfg: StrategyConfig) -> StrategyOutput:
    fn = strategies.get(cfg.strategy)
    if fn is None:
        fail("unknown_strategy", "strategy is not registered")
    df = candle_frame(inp.candles, cfg.columns)
    try:
        decisions = fn(df, dict(cfg.params))
    except ValueError:  # strategy text may echo parameter values: fixed reason only
        fail("invalid_params", "the strategy rejected its parameters")
    ts = _ts_strings(df)
    sides = [str(s) for s in decisions.side.tolist()]
    input_cols = [str(x) for x in decisions.inputs.columns]
    rows: list[dict[str, Scalar]] = []
    for i in range(len(df)):
        row: dict[str, Scalar] = {"ts": ts[i], "side": sides[i]}
        for col in input_cols:
            row[col] = _cell(decisions.inputs[col].iloc[i])
        rows.append(row)
    cols = [Column(name="ts", dtype="datetime"), Column(name="side", dtype="string")]
    cols += [Column(name=x, dtype="number") for x in input_cols]
    signals = [
        Signal(ts=ts[i], side="BUY" if s == "BUY" else "SELL")
        for i, s in enumerate(sides)
        if s in ("BUY", "SELL")
    ]
    return StrategyOutput(
        table=new_table(cols, rows),
        signals=signals,
        buy_count=sum(1 for s in signals if s.side == "BUY"),
        sell_count=sum(1 for s in signals if s.side == "SELL"),
    )


# --- specs ----------------------------------------------------------------------------------


def plugins() -> list[Any]:
    R = Category.research
    return [
        make(
            plugin_id="research.indicators.compute",
            name="Compute technical indicators",
            description="EMA, SMA, RSI, ATR, ADX, MACD, Bollinger and VWAP on a candle Table, "
            "using the canonical research indicators (parse_spec + compute_spec; no lookahead, "
            "same formulas as the chart and the screener).",
            category=R,
            capabilities={
                "research.indicator",
                "research.indicator.ema",
                "research.indicator.sma",
                "research.indicator.rsi",
                "research.indicator.atr",
                "research.indicator.adx",
                "research.indicator.macd",
                "research.indicator.bollinger",
                "research.indicator.vwap",
            },
            input_model=CandlesInput,
            config_model=IndicatorsConfig,
            output_model=IndicatorsOutput,
            handler=compute_indicators,
            limits=TABLE,
            wraps="app.agents.research.indicators:compute_spec",
            deps=_PANDAS,
            tests=("test_indicators_equal_direct_calls",),
            tags={"trading", "candles"},
        ),
        make(
            plugin_id="research.structure.detect",
            name="Market structure",
            description="Last confirmed swing high/low and up/down/range trend per bar "
            "(pivot k bars each side, reported only once confirmed).",
            category=R,
            capabilities={"research.structure"},
            input_model=CandlesInput,
            config_model=StructureConfig,
            output_model=IndicatorsOutput,
            handler=market_structure,
            limits=TABLE,
            wraps="app.agents.research.indicators:structure",
            deps=_PANDAS,
            tests=("test_structure_equals_direct_call",),
            tags={"trading", "candles"},
        ),
        make(
            plugin_id="research.ohlc.validate",
            name="Validate OHLC candles",
            description="Candle data quality: high >= max(open, close), low <= min(open, "
            "close), high >= low, positive prices, non-negative volume, strictly increasing "
            "timestamps inside a plausible window (catches wrong epoch units), and gaps for a "
            "given bar size.",
            category=R,
            capabilities={"research.ohlc.validate", "table.validate"},
            input_model=CandlesInput,
            config_model=OhlcValidateConfig,
            output_model=OhlcValidateOutput,
            handler=validate_ohlc,
            limits=TABLE_TO_SMALL,
            tests=("test_ohlc_validate",),
            tags={"trading", "candles", "quality"},
        ),
        make(
            plugin_id="research.strategy.signals",
            name="Strategy signals",
            description="Run a registered deterministic strategy (ema_cross, ema_pullback) over "
            "candles: BUY / SELL / NO_TRADE per closed bar plus the inputs it used.",
            category=R,
            capabilities={"research.strategy.signals"},
            input_model=CandlesInput,
            config_model=StrategyConfig,
            output_model=StrategyOutput,
            handler=strategy_signals,
            limits=TABLE,
            wraps="app.agents.research.strategies:REGISTRY",
            deps=_PANDAS,
            tests=("test_strategy_signals_equal_direct_call",),
            tags={"trading", "candles"},
        ),
    ]
