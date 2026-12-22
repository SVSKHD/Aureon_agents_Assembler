"""Phase 2 demonstration workflows, as data.

Three routine jobs built only from existing built-in plugins, each step pinned to an exact
version. They run on the ordinary orchestrator (``workflows.create_version`` ->
``workflows.start_run`` -> ``app.workers.orchestrator.run_once``) and make no model calls.

* A ``demo.products_compare``: products CSV -> name key -> dedupe -> drop invalid prices ->
  USD->EUR -> cheapest per category -> join -> premium over the category's cheapest -> price
  rank -> structured JSON result.
* B ``demo.flights_compare`` (JSON) and ``demo.flights_compare_xlsx`` (the same flights as an
  .xlsx): parse -> timestamps to UTC -> prices to USD and durations to minutes -> drop
  invalid / over-stopped flights -> dedupe -> weighted score and rank -> price/duration
  statistics -> comparison artifact (``report.artifact.draft``; the executor persists it as an
  ``ai.artifacts`` row owned by the run's user).
* C ``demo.candles_daily``: hourly candles CSV -> timestamps -> OHLC validation -> daily
  resample -> statistics -> candlestick chart data -> structured JSON result.

Run-time content (CSV / JSON text, base64 .xlsx) is passed as run inputs keyed by step
(:func:`run_inputs`), never as file paths. The default exchange ``RATES`` are fixed demo values
(value of one unit in USD), overridable per run. Pure module: no I/O.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.plugins.workflows import WorkflowDefinition

# value of one unit of each currency in USD (fixed demo rates, not market data)
RATES: dict[str, float] = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27}

PRODUCTS = "demo.products_compare"
FLIGHTS = "demo.flights_compare"
FLIGHTS_XLSX = "demo.flights_compare_xlsx"
CANDLES = "demo.candles_daily"

# The step whose run input carries the raw content, per workflow.
CONTENT_STEP: dict[str, tuple[str, str]] = {
    PRODUCTS: ("parse", "text"),
    FLIGHTS: ("parse", "text"),
    FLIGHTS_XLSX: ("parse", "content_base64"),
    CANDLES: ("parse", "text"),
}

PRODUCTS_DEF: dict[str, Any] = {
    "id": PRODUCTS,
    "title": "Product price comparison",
    "description": (
        "Parse a products CSV, normalise names, remove duplicates and invalid prices, convert "
        "to EUR, compare each price with the cheapest in its category and rank by price."
    ),
    "steps": [
        {"key": "parse", "plugin": "data.csv.parse@1.0.0"},
        {
            "key": "names",
            "plugin": "text.normalize@1.0.0",
            "input_refs": {"table": "step:parse.table"},
            "config": {"column": "name", "case": "casefold", "target": "name_key"},
        },
        {
            "key": "dedupe",
            "plugin": "data.table.dedupe@1.0.0",
            "input_refs": {"table": "step:names.table"},
            "config": {"keys": ["name_key", "category", "price"]},
        },
        {
            "key": "valid",
            "plugin": "data.table.filter@1.0.0",
            "input_refs": {"table": "step:dedupe.table"},
            "config": {"where": {"column": "price", "op": "gt", "value": 0}},
        },
        {
            "key": "currency",
            "plugin": "data.units.normalize@1.0.0",
            "inputs": {"rates": RATES},
            "input_refs": {"table": "step:valid.table"},
            "config": {
                "conversions": [
                    {
                        "kind": "currency",
                        "column": "price",
                        "currency": "USD",
                        "to": "EUR",
                        "target": "price_eur",
                    }
                ]
            },
        },
        {
            "key": "cheapest",
            "plugin": "data.table.aggregate@1.0.0",
            "input_refs": {"table": "step:currency.table"},
            "config": {
                "group_by": ["category"],
                "aggregations": [{"op": "min", "column": "price_eur", "name": "category_min"}],
            },
        },
        {
            "key": "joined",
            "plugin": "data.table.join@1.0.0",
            "input_refs": {"left": "step:currency.table", "right": "step:cheapest.table"},
            "config": {"on": ["category"], "how": "left"},
        },
        {
            "key": "compare",
            "plugin": "analysis.compare.numeric@1.0.0",
            "input_refs": {"table": "step:joined.table"},
            "config": {
                "comparisons": [
                    {
                        "left": "price_eur",
                        "right": "category_min",
                        "diff_name": "premium_eur",
                        "pct_name": "premium_pct",
                        "digits": 2,
                    }
                ]
            },
        },
        {
            "key": "rank",
            "plugin": "analysis.rank@1.0.0",
            "input_refs": {"table": "step:compare.table"},
            "config": {
                "column": "price_eur",
                "descending": False,
                "method": "min",
                "target": "price_rank",
            },
        },
        {
            "key": "result",
            "plugin": "report.json.result@1.0.0",
            "inputs": {
                "title": "Product price comparison",
                "summary": "Products ranked by EUR price (1 = cheapest), with the premium "
                "over the cheapest product in the same category.",
            },
            "input_refs": {"tables": "step:rank"},
        },
    ],
}


def _flights_def(workflow_id: str, parse: dict[str, Any], title: str) -> dict[str, Any]:
    return {
        "id": workflow_id,
        "title": title,
        "description": (
            "Normalise flight times, prices (to USD) and durations (to minutes), drop invalid "
            "or over-stopped flights and duplicates, score (price 60%, duration 30%, stops "
            "10%), summarise, and save the comparison as an artifact."
        ),
        "steps": [
            parse,
            {
                "key": "times",
                "plugin": "data.datetime.normalize@1.0.0",
                "input_refs": {"table": "step:parse.table"},
                "config": {"columns": ["dep", "arr"]},
            },
            {
                "key": "units",
                "plugin": "data.units.normalize@1.0.0",
                "inputs": {"rates": RATES},
                "input_refs": {"table": "step:times.table"},
                "config": {
                    "conversions": [
                        {
                            "kind": "currency",
                            "column": "price.amount",
                            "currency_column": "price.currency",
                            "to": "USD",
                            "target": "price_usd",
                        },
                        {
                            "kind": "duration",
                            "column": "duration",
                            "to": "minutes",
                            "target": "duration_min",
                            "digits": 0,
                        },
                    ]
                },
            },
            {
                "key": "valid",
                "plugin": "data.table.filter@1.0.0",
                "input_refs": {"table": "step:units.table"},
                "config": {
                    "where": {
                        "all": [
                            {"column": "price_usd", "op": "gt", "value": 0},
                            {"column": "duration_min", "op": "gt", "value": 0},
                            {"column": "stops", "op": "le", "value": 1},
                        ]
                    }
                },
            },
            {
                "key": "dedupe",
                "plugin": "data.table.dedupe@1.0.0",
                "input_refs": {"table": "step:valid.table"},
                "config": {"keys": ["id"]},
            },
            {
                "key": "score",
                "plugin": "analysis.score.weighted@1.0.0",
                "input_refs": {"table": "step:dedupe.table"},
                "config": {
                    "criteria": [
                        {"column": "price_usd", "weight": 0.6, "direction": "lower_better"},
                        {"column": "duration_min", "weight": 0.3, "direction": "lower_better"},
                        {"column": "stops", "weight": 0.1, "direction": "lower_better"},
                    ],
                    "target": "score",
                    "rank_target": "score_rank",
                    "digits": 6,
                },
            },
            {
                "key": "stats",
                "plugin": "analysis.stats.summary@1.0.0",
                "input_refs": {"table": "step:score.table"},
                "config": {"columns": ["price_usd", "duration_min", "score"]},
            },
            {
                "key": "artifact",
                "plugin": "report.artifact.draft@1.0.0",
                "inputs": {"kind": "table", "title": f"{title}: ranked flights"},
                "input_refs": {"data": "step:score.table"},
            },
        ],
    }


FLIGHTS_DEF: dict[str, Any] = _flights_def(
    FLIGHTS,
    {
        "key": "parse",
        "plugin": "data.json.parse@1.0.0",
        "config": {"records_path": "flights"},
    },
    "Flight comparison",
)

FLIGHTS_XLSX_DEF: dict[str, Any] = _flights_def(
    FLIGHTS_XLSX,
    {"key": "parse", "plugin": "data.excel.parse@1.0.0"},
    "Flight comparison (Excel)",
)

CANDLES_DEF: dict[str, Any] = {
    "id": CANDLES,
    "title": "Daily candles from hourly bars",
    "description": (
        "Parse hourly OHLCV candles, normalise timestamps to UTC, validate the OHLC series "
        "(1h bars), resample to daily candles, summarise and emit candlestick chart data."
    ),
    "steps": [
        {"key": "parse", "plugin": "data.csv.parse@1.0.0"},
        {
            "key": "times",
            "plugin": "data.datetime.normalize@1.0.0",
            "input_refs": {"table": "step:parse.table"},
            "config": {"columns": ["ts"]},
        },
        {
            "key": "validate",
            "plugin": "research.ohlc.validate@1.0.0",
            "input_refs": {"candles": "step:times.table"},
            "config": {"interval_seconds": 3600},
        },
        {
            "key": "daily",
            "plugin": "analysis.timeseries.resample@1.0.0",
            "input_refs": {"table": "step:times.table"},
            "config": {"time_column": "ts", "interval": "1d", "ohlc": {}},
        },
        {
            "key": "stats",
            "plugin": "analysis.stats.summary@1.0.0",
            "input_refs": {"table": "step:daily.table"},
            "config": {"columns": ["open", "high", "low", "close", "volume"]},
        },
        {
            "key": "chart",
            "plugin": "report.chart.data@1.0.0",
            "input_refs": {"table": "step:daily.table"},
            "config": {"kind": "candlestick", "x": "ts", "title": "Daily candles"},
        },
        {
            "key": "result",
            "plugin": "report.json.result@1.0.0",
            "inputs": {
                "title": "Daily candles",
                "summary": "Hourly bars validated and resampled to daily OHLCV; "
                "chart-ready candlestick series under data.",
            },
            "input_refs": {"tables": "step:daily", "data": "step:chart"},
        },
    ],
}

DEFINITIONS: dict[str, dict[str, Any]] = {
    PRODUCTS: PRODUCTS_DEF,
    FLIGHTS: FLIGHTS_DEF,
    FLIGHTS_XLSX: FLIGHTS_XLSX_DEF,
    CANDLES: CANDLES_DEF,
}


def definition(workflow_id: str) -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(DEFINITIONS[workflow_id])


def run_inputs(workflow_id: str, content: str) -> dict[str, dict[str, Any]]:
    """The per-step run inputs that carry `content` (CSV/JSON text or base64 .xlsx)."""
    step, name = CONTENT_STEP[workflow_id]
    return {step: {name: content}}


FLIGHT_COLUMNS = (
    "id",
    "route.from",
    "route.to",
    "dep",
    "arr",
    "duration",
    "price.amount",
    "price.currency",
    "stops",
)


def flights_xlsx_base64(flights_json: str) -> str:
    """The flights of a ``{"flights": [...]}`` document as a one-sheet .xlsx, base64 (built in
    memory; the column names are the dotted paths ``data.json.parse`` flattens to)."""
    import base64
    import io
    import json

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Flights"
    ws.append(list(FLIGHT_COLUMNS))
    for f in json.loads(flights_json)["flights"]:
        flat = {
            "route.from": f["route"]["from"],
            "route.to": f["route"]["to"],
            "price.amount": f["price"]["amount"],
            "price.currency": f["price"]["currency"],
            **{k: v for k, v in f.items() if k not in ("route", "price")},
        }
        ws.append([flat.get(c) for c in FLIGHT_COLUMNS])
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode()


def plugin_refs(workflow_id: str) -> set[str]:
    return {s["plugin"] for s in DEFINITIONS[workflow_id]["steps"]}


def shared_plugins(workflow_ids: list[str] | None = None) -> dict[str, set[str]]:
    """plugin ref -> the workflows (of those given) that pin it, for refs pinned by >= 2."""
    users: dict[str, set[str]] = defaultdict(set)
    for wid in workflow_ids or list(DEFINITIONS):
        for ref in plugin_refs(wid):
            users[ref].add(wid)
    return {ref: wfs for ref, wfs in sorted(users.items()) if len(wfs) >= 2}


__all__ = [
    "CANDLES",
    "DEFINITIONS",
    "FLIGHTS",
    "FLIGHTS_XLSX",
    "PRODUCTS",
    "RATES",
    "definition",
    "plugin_refs",
    "run_inputs",
    "shared_plugins",
]
