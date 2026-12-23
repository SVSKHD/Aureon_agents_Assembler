"""Shared data model and capability vocabulary of the built-in plugin library.

Every table plugin takes and returns the same `Table`, so the output of one plugin is a valid
input of the next (``data.csv.parse`` -> ``data.table.dedupe`` -> ``analysis.rank`` ->
``report.csv.export``). A table is plain JSON: a column list and row dicts whose values are
scalars (str, int, float, bool or None). Dates and timestamps travel as ISO-8601 strings
(timestamps in UTC with a trailing ``Z``); the column's ``dtype`` says how to read them.

Bounds (checked on every validation, before any handler runs): at most 200,000 rows, 500
columns, 10,000 characters per string cell and 200 per column name; floats must be finite.

Capability vocabulary
---------------------
Capability tags are dotted lower-case words (``domain.verb[.qualifier]``). Discovery matches
on them exactly, so the list is closed: a new tag is added here first (tested by
tests/test_plugins_library_unit.py::test_capabilities_in_vocabulary).

* table.parse.csv / table.parse.excel / table.parse.json - build a Table from content
* table.inspect.schema, table.detect.dtypes, table.map.columns, table.validate
* table.normalize.datetime, table.normalize.units, table.normalize.currency,
  table.normalize.duration
* table.filter, table.sort, table.aggregate, table.dedupe, table.detect.missing,
  table.transform.columns, table.join
* analysis.compare.numeric, analysis.stats.summary, analysis.rank, analysis.score.weighted,
  analysis.percent, analysis.threshold, analysis.timeseries.resample, analysis.ohlc.resample,
  analysis.outliers
* text.normalize, text.match.regex, text.extract.fields, text.extract.urls,
  text.match.keywords, text.detect.duplicates
* report.json, report.export.csv, report.export.excel, report.chart.data,
  report.table.summary, report.artifact.draft
* research.indicator, research.indicator.ema / .sma / .rsi / .atr / .adx / .macd /
  .bollinger / .vwap, research.structure, research.ohlc.validate, research.strategy.signals
* document.extract.text
* agent.action (orchestrator ACTIONS) and agent.freefall
* places (app/plugins/library/places.py): geo.parse.maps_url, geo.distance, geo.route.order,
  geo.dedupe, geo.hours.check, trip.conflicts, trip.candidates.filter, trip.schedule.suggest
* future contracts: net.fetch, net.browser.render, html.extract, mail.search, mail.draft
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, model_validator

from app.plugins.contract import ResourceLimits, Strict

MAX_ROWS = 200_000
MAX_COLUMNS = 500
MAX_CELL_CHARS = 10_000
MAX_NAME_CHARS = 200
MAX_TEXT_CHARS = 10_000_000  # raw CSV / JSON text input
MAX_XLSX_BYTES = 10_000_000  # decoded .xlsx size
MAX_TEXT_ITEMS = 50_000  # text plugins: items per call
MAX_TEXT_ITEM_CHARS = 100_000

Scalar = str | int | float | bool | None
DType = Literal["string", "integer", "number", "boolean", "date", "datetime", "unknown"]

CAPABILITIES: frozenset[str] = frozenset(
    {
        "table.parse.csv",
        "table.parse.excel",
        "table.parse.json",
        "table.inspect.schema",
        "table.detect.dtypes",
        "table.map.columns",
        "table.validate",
        "table.normalize.datetime",
        "table.normalize.units",
        "table.normalize.currency",
        "table.normalize.duration",
        "table.filter",
        "table.sort",
        "table.aggregate",
        "table.dedupe",
        "table.detect.missing",
        "table.transform.columns",
        "table.join",
        "analysis.compare.numeric",
        "analysis.stats.summary",
        "analysis.rank",
        "analysis.score.weighted",
        "analysis.percent",
        "analysis.threshold",
        "analysis.timeseries.resample",
        "analysis.ohlc.resample",
        "analysis.outliers",
        "text.normalize",
        "text.match.regex",
        "text.extract.fields",
        "text.extract.urls",
        "text.match.keywords",
        "text.detect.duplicates",
        "report.json",
        "report.export.csv",
        "report.export.excel",
        "report.chart.data",
        "report.table.summary",
        "report.artifact.draft",
        "research.indicator",
        "research.indicator.ema",
        "research.indicator.sma",
        "research.indicator.rsi",
        "research.indicator.atr",
        "research.indicator.adx",
        "research.indicator.macd",
        "research.indicator.bollinger",
        "research.indicator.vwap",
        "research.structure",
        "research.ohlc.validate",
        "research.strategy.signals",
        "document.extract.text",
        "agent.action",
        "agent.freefall",
        "geo.parse.maps_url",
        "geo.distance",
        "geo.route.order",
        "geo.dedupe",
        "geo.hours.check",
        "trip.conflicts",
        "trip.candidates.filter",
        "trip.schedule.suggest",
        "net.fetch",
        "net.browser.render",
        "html.extract",
        "mail.search",
        "mail.draft",
    }
)

# Resource classes (memory/cpu are advisory in-process, enforced by the Phase 3 sandbox).
SMALL = ResourceLimits(
    timeout_seconds=10,
    max_input_bytes=2_000_000,
    max_output_bytes=2_000_000,
    memory_mb=128,
    cpu_seconds=10,
)
TABLE = ResourceLimits(
    timeout_seconds=60,
    max_input_bytes=64_000_000,
    max_output_bytes=64_000_000,
    memory_mb=1024,
    cpu_seconds=60,
)
TABLE_TO_SMALL = ResourceLimits(
    timeout_seconds=60,
    max_input_bytes=64_000_000,
    max_output_bytes=4_000_000,
    memory_mb=1024,
    cpu_seconds=60,
)
INGEST = ResourceLimits(
    timeout_seconds=120,
    max_input_bytes=16_000_000,
    max_output_bytes=64_000_000,
    memory_mb=1024,
    cpu_seconds=120,
)
TEXT = ResourceLimits(
    timeout_seconds=60,
    max_input_bytes=16_000_000,
    max_output_bytes=32_000_000,
    memory_mb=512,
    cpu_seconds=60,
)


class Column(Strict):
    name: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    dtype: DType = "unknown"


class Table(Strict):
    """A bounded, JSON-native table shared by every table plugin."""

    columns: list[Column] = Field(default_factory=list, max_length=MAX_COLUMNS)
    rows: list[dict[str, Scalar]] = Field(default_factory=list, max_length=MAX_ROWS)

    @model_validator(mode="after")
    def _check(self) -> Table:
        names = [c.name for c in self.columns]
        known = set(names)
        if len(known) != len(names):
            raise ValueError("column names must be unique")
        for i, row in enumerate(self.rows):
            for k, v in row.items():
                if k not in known:
                    raise ValueError(f"row {i}: unknown column {k[:40]!r}")
                if isinstance(v, str):
                    if len(v) > MAX_CELL_CHARS:
                        raise ValueError(f"row {i}: cell longer than {MAX_CELL_CHARS} characters")
                elif isinstance(v, float) and not math.isfinite(v):
                    raise ValueError(f"row {i}: non-finite number")
        return self

    @property
    def names(self) -> list[str]:
        return [c.name for c in self.columns]

    def dtype(self, name: str) -> DType:
        for c in self.columns:
            if c.name == name:
                return c.dtype
        return "unknown"


class TableOutput(Strict):
    table: Table


class TableInput(Strict):
    table: Table


class Issue(Strict):
    code: str
    message: str
    row_index: int | None = None
    column: str | None = None
