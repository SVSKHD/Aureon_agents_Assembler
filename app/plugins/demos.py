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
Phase 3 adds graph (schema_version 2) versions at the end of this module: A'
``demo.products_parallel``, B' ``demo.flights_conditional`` and C' ``demo.trading_research``.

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
from app.workflows.definition import WorkflowDefinitionV2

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


# --- Phase 3: graph (v2) demonstrations ---------------------------------------------------------
#
# The same built-in plugin library, as dependency graphs (app/workflows): independent steps run
# in parallel, `when` conditions skip branches deterministically, `$first` consumes whichever
# optional branch ran. Run inputs are declared and passed by name (`run_inputs_v2`). Zero AI:
# every definition is python_only (the runtime refuses any model call during their steps).

PRODUCTS_V2 = "demo.products_parallel"
FLIGHTS_V2 = "demo.flights_conditional"
TRADING_V2 = "demo.trading_research"

_TABLE = "step:{}.table"


def _t(key: str) -> str:
    return _TABLE.format(key)


PRODUCTS_V2_DEF: dict[str, Any] = {
    "schema_version": 2,
    "id": PRODUCTS_V2,
    "title": "Parallel product comparison",
    "description": (
        "Ingest a products CSV, normalise names, dedupe, drop invalid prices, convert to EUR; "
        "then, in parallel, the cheapest and dearest product per category, price statistics "
        "and a price rank; merge them, compute the premium over the category's cheapest, rank "
        "by premium and save a comparison artifact."
    ),
    "python_only": True,
    "max_parallel": 3,
    "budget": {"max_steps": 32, "max_wall_seconds": 600, "max_ai_calls": 0},
    "inputs": {"products_csv": {"type": "string", "description": "products CSV text"}},
    "steps": [
        {
            "key": "ingest",
            "plugin": "data.csv.parse@1.0.0",
            "inputs": {"text": {"$input": "products_csv"}},
        },
        {
            "key": "names",
            "plugin": "text.normalize@1.0.0",
            "depends_on": ["ingest"],
            "input_refs": {"table": _t("ingest")},
            "config": {"column": "name", "case": "casefold", "target": "name_key"},
        },
        {
            "key": "dedupe",
            "plugin": "data.table.dedupe@1.0.0",
            "depends_on": ["names"],
            "input_refs": {"table": _t("names")},
            "config": {"keys": ["name_key", "category", "price"]},
        },
        {
            "key": "valid",
            "plugin": "data.table.filter@1.0.0",
            "depends_on": ["dedupe"],
            "input_refs": {"table": _t("dedupe")},
            "config": {"where": {"column": "price", "op": "gt", "value": 0}},
        },
        {
            "key": "normalize",
            "plugin": "data.units.normalize@1.0.0",
            "depends_on": ["valid"],
            "inputs": {"rates": RATES},
            "input_refs": {"table": _t("valid")},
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
        # --- independent comparisons (parallel) ---
        {
            "key": "cheapest",
            "plugin": "data.table.aggregate@1.0.0",
            "depends_on": ["normalize"],
            "input_refs": {"table": _t("normalize")},
            "config": {
                "group_by": ["category"],
                "aggregations": [{"op": "min", "column": "price_eur", "name": "category_min"}],
            },
        },
        {
            "key": "dearest",
            "plugin": "data.table.aggregate@1.0.0",
            "depends_on": ["normalize"],
            "input_refs": {"table": _t("normalize")},
            "config": {
                "group_by": ["category"],
                "aggregations": [{"op": "max", "column": "price_eur", "name": "category_max"}],
            },
        },
        {
            "key": "stats",
            "plugin": "analysis.stats.summary@1.0.0",
            "depends_on": ["normalize"],
            "input_refs": {"table": _t("normalize")},
            "config": {"columns": ["price_eur"]},
        },
        {
            "key": "price_rank",
            "plugin": "analysis.rank@1.0.0",
            "depends_on": ["normalize"],
            "input_refs": {"table": _t("normalize")},
            "config": {
                "column": "price_eur",
                "descending": False,
                "method": "min",
                "target": "price_rank",
            },
        },
        # --- merge ---
        {
            "key": "merge_min",
            "plugin": "data.table.join@1.0.0",
            "depends_on": ["price_rank", "cheapest"],
            "input_refs": {"left": _t("price_rank"), "right": _t("cheapest")},
            "config": {"on": ["category"], "how": "left"},
        },
        {
            "key": "merge_max",
            "plugin": "data.table.join@1.0.0",
            "depends_on": ["merge_min", "dearest"],
            "input_refs": {"left": _t("merge_min"), "right": _t("dearest")},
            "config": {"on": ["category"], "how": "left"},
        },
        {
            "key": "premium",
            "plugin": "analysis.compare.numeric@1.0.0",
            "depends_on": ["merge_max"],
            "input_refs": {"table": _t("merge_max")},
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
            "depends_on": ["premium"],
            "input_refs": {"table": _t("premium")},
            "config": {
                "column": "premium_eur",
                "descending": False,
                "method": "min",
                "target": "value_rank",
            },
        },
        {
            "key": "result",
            "plugin": "report.json.result@1.0.0",
            "depends_on": ["rank", "stats"],
            "inputs": {
                "title": "Parallel product comparison",
                "summary": "Products with their EUR price rank, the cheapest and dearest "
                "price of their category and the premium over the cheapest.",
            },
            "input_refs": {"tables": "step:rank", "data": "step:stats"},
        },
        {
            "key": "artifact",
            "plugin": "report.artifact.draft@1.0.0",
            "depends_on": ["rank"],
            "inputs": {"kind": "table", "title": "Product comparison"},
            "input_refs": {"data": _t("rank")},
        },
    ],
}

_FIRST = {"$first": [_t("budget"), _t("nonstop"), _t("dedupe")]}

FLIGHTS_V2_DEF: dict[str, Any] = {
    "schema_version": 2,
    "id": FLIGHTS_V2,
    "title": "Conditional flight comparison",
    "description": (
        "Normalise and validate flights; optional filters (non-stop only, budget cap) run only "
        "when their run input asks for them; rank by price, duration and stops in parallel, "
        "merge the ranks, score and rank the flights and save the result. An issues summary "
        "runs only when validation removed rows."
    ),
    "python_only": True,
    "max_parallel": 3,
    "budget": {"max_steps": 32, "max_ai_calls": 0},
    "inputs": {
        "flights_json": {"type": "string"},
        "prefer_nonstop": {"type": "boolean", "default": False},
        "budget_filter": {"type": "boolean", "default": False},
    },
    "steps": [
        {
            "key": "parse",
            "plugin": "data.json.parse@1.0.0",
            "inputs": {"text": {"$input": "flights_json"}},
            "config": {"records_path": "flights"},
        },
        {
            "key": "times",
            "plugin": "data.datetime.normalize@1.0.0",
            "depends_on": ["parse"],
            "input_refs": {"table": _t("parse")},
            "config": {"columns": ["dep", "arr"]},
        },
        {
            "key": "units",
            "plugin": "data.units.normalize@1.0.0",
            "depends_on": ["times"],
            "inputs": {"rates": RATES},
            "input_refs": {"table": _t("times")},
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
            "depends_on": ["units"],
            "input_refs": {"table": _t("units")},
            "config": {
                "where": {
                    "all": [
                        {"column": "price_usd", "op": "gt", "value": 0},
                        {"column": "duration_min", "op": "gt", "value": 0},
                    ]
                }
            },
        },
        {
            "key": "dedupe",
            "plugin": "data.table.dedupe@1.0.0",
            "depends_on": ["valid"],
            "input_refs": {"table": _t("valid")},
            "config": {"keys": ["id"]},
        },
        {
            "key": "issues",
            "plugin": "report.table.summary@1.0.0",
            "depends_on": ["valid", "units"],
            "when": {"op": "gt", "args": [{"ref": "step:valid.removed"}, 0]},
            "input_refs": {"table": _t("units")},
            "config": {
                "title": "Rows before validation",
                "columns": ["id", "price_usd", "duration_min"],
            },
        },
        # --- conditional filters ---
        {
            "key": "nonstop",
            "plugin": "data.table.filter@1.0.0",
            "depends_on": ["dedupe"],
            "when": {"op": "eq", "args": [{"input": "prefer_nonstop"}, True]},
            "input_refs": {"table": _t("dedupe")},
            "config": {"where": {"column": "stops", "op": "eq", "value": 0}},
        },
        {
            "key": "budget",
            "plugin": "data.table.filter@1.0.0",
            "depends_on": ["dedupe", "nonstop"],
            "trigger_rule": "none_failed",
            "when": {"op": "eq", "args": [{"input": "budget_filter"}, True]},
            "inputs": {"table": {"$first": [_t("nonstop"), _t("dedupe")]}},
            "config": {"where": {"column": "price_usd", "op": "le", "value": 500}},
        },
        # --- independent comparisons (parallel) ---
        {
            "key": "by_price",
            "plugin": "analysis.rank@1.0.0",
            "depends_on": ["budget"],
            "trigger_rule": "none_failed",
            "inputs": {"table": _FIRST},
            "config": {
                "column": "price_usd",
                "descending": False,
                "method": "min",
                "target": "price_rank",
            },
        },
        {
            "key": "by_duration",
            "plugin": "analysis.rank@1.0.0",
            "depends_on": ["budget"],
            "trigger_rule": "none_failed",
            "inputs": {"table": _FIRST},
            "config": {
                "column": "duration_min",
                "descending": False,
                "method": "min",
                "target": "duration_rank",
            },
        },
        {
            "key": "by_stops",
            "plugin": "analysis.rank@1.0.0",
            "depends_on": ["budget"],
            "trigger_rule": "none_failed",
            "inputs": {"table": _FIRST},
            "config": {
                "column": "stops",
                "descending": False,
                "method": "min",
                "target": "stops_rank",
            },
        },
        # --- merge and rank ---
        {
            "key": "merge_pd",
            "plugin": "data.table.join@1.0.0",
            "depends_on": ["by_price", "by_duration"],
            "input_refs": {"left": _t("by_price"), "right": _t("by_duration")},
            "config": {"on": ["id"], "how": "inner", "suffix": "_d"},
        },
        {
            "key": "merge_all",
            "plugin": "data.table.join@1.0.0",
            "depends_on": ["merge_pd", "by_stops"],
            "input_refs": {"left": _t("merge_pd"), "right": _t("by_stops")},
            "config": {"on": ["id"], "how": "inner", "suffix": "_s"},
        },
        {
            "key": "ranks",
            "plugin": "data.table.map_columns@1.0.0",
            "depends_on": ["merge_all"],
            "input_refs": {"table": _t("merge_all")},
            "config": {
                "select": [
                    "id",
                    "route.from",
                    "route.to",
                    "price_usd",
                    "duration_min",
                    "stops",
                    "price_rank",
                    "duration_rank",
                    "stops_rank",
                ]
            },
        },
        {
            "key": "score",
            "plugin": "analysis.score.weighted@1.0.0",
            "depends_on": ["ranks"],
            "input_refs": {"table": _t("ranks")},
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
            "key": "result",
            "plugin": "report.json.result@1.0.0",
            "depends_on": ["score"],
            "inputs": {
                "title": "Conditional flight comparison",
                "summary": "Flights ranked by weighted score, with their price, duration "
                "and stops ranks.",
            },
            "input_refs": {"tables": "step:score"},
        },
        {
            "key": "artifact",
            "plugin": "report.artifact.draft@1.0.0",
            "depends_on": ["score"],
            "inputs": {"kind": "table", "title": "Conditional flight comparison: ranked flights"},
            "input_refs": {"data": _t("score")},
        },
    ],
}

TRADING_V2_DEF: dict[str, Any] = {
    "schema_version": 2,
    "id": TRADING_V2,
    "title": "Trading research pipeline",
    "description": (
        "Historical candles (CSV fixture, no live data, no broker): normalise and validate; "
        "when the series is valid, compute indicators, market structure, strategy signals, "
        "daily candles and statistics in parallel; merge the research table, aggregate the "
        "findings, and emit chart-ready daily candles and a research artifact. Research only: "
        "no orders, no backtest."
    ),
    "python_only": True,
    "max_parallel": 3,
    "budget": {"max_steps": 32, "max_ai_calls": 0},
    "inputs": {"candles_csv": {"type": "string"}},
    "steps": [
        {
            "key": "candles",
            "plugin": "data.csv.parse@1.0.0",
            "inputs": {"text": {"$input": "candles_csv"}},
        },
        {
            "key": "times",
            "plugin": "data.datetime.normalize@1.0.0",
            "depends_on": ["candles"],
            "input_refs": {"table": _t("candles")},
            "config": {"columns": ["ts"]},
        },
        {
            "key": "validate",
            "plugin": "research.ohlc.validate@1.0.0",
            "depends_on": ["times"],
            "input_refs": {"candles": _t("times")},
            "config": {"interval_seconds": 3600},
        },
        # --- independent research calculations (parallel), only on a valid series ---
        *[
            {
                "key": key,
                "plugin": plugin,
                "depends_on": ["times", "validate"],
                "when": {"op": "eq", "args": [{"ref": "step:validate.valid"}, True]},
                "input_refs": {ref_name: _t("times")},
                "config": config,
            }
            for key, plugin, ref_name, config in (
                (
                    "indicators",
                    "research.indicators.compute@1.0.0",
                    "candles",
                    {"specs": ["ema:9", "rsi:14", "atr:14"]},
                ),
                ("structure", "research.structure.detect@1.0.0", "candles", {"k": 3}),
                (
                    "signals",
                    "research.strategy.signals@1.0.0",
                    "candles",
                    {"strategy": "ema_cross"},
                ),
                (
                    "daily",
                    "analysis.timeseries.resample@1.0.0",
                    "table",
                    {"time_column": "ts", "interval": "1d", "ohlc": {}},
                ),
                (
                    "stats",
                    "analysis.stats.summary@1.0.0",
                    "table",
                    {"columns": ["close", "volume"]},
                ),
            )
        ],
        # --- aggregate ---
        {
            "key": "research_join",
            "plugin": "data.table.join@1.0.0",
            "depends_on": ["indicators", "structure"],
            "input_refs": {"left": _t("indicators"), "right": _t("structure")},
            "config": {"on": ["ts"], "how": "left", "suffix": "_structure"},
        },
        {
            "key": "research",
            "plugin": "data.table.map_columns@1.0.0",
            "depends_on": ["research_join"],
            "input_refs": {"table": _t("research_join")},
            "config": {},
        },
        {
            "key": "chart",
            "plugin": "report.chart.data@1.0.0",
            "depends_on": ["daily"],
            "input_refs": {"table": _t("daily")},
            "config": {"kind": "candlestick", "x": "ts", "title": "Daily candles"},
        },
        {
            "key": "findings",
            "plugin": "report.json.result@1.0.0",
            "depends_on": ["research", "signals", "validate", "stats"],
            "inputs": {
                "title": "Trading research findings",
                "summary": "Indicator and structure table per hourly candle, strategy "
                "signals (research only) and validation counts.",
            },
            "input_refs": {
                "tables": "step:research",
                "data": "step:signals",
                "metrics": "step:validate.counts",
            },
        },
        {
            "key": "artifact",
            "plugin": "report.artifact.draft@1.0.0",
            "depends_on": ["findings", "chart"],
            "inputs": {"kind": "json", "title": "Trading research"},
            "input_refs": {"data": "step:findings.result"},
        },
    ],
}

DEFINITIONS_V2: dict[str, dict[str, Any]] = {
    PRODUCTS_V2: PRODUCTS_V2_DEF,
    FLIGHTS_V2: FLIGHTS_V2_DEF,
    TRADING_V2: TRADING_V2_DEF,
}
CONTENT_INPUT_V2: dict[str, str] = {
    PRODUCTS_V2: "products_csv",
    FLIGHTS_V2: "flights_json",
    TRADING_V2: "candles_csv",
}


def definition_v2(workflow_id: str) -> WorkflowDefinitionV2:
    return WorkflowDefinitionV2.model_validate(DEFINITIONS_V2[workflow_id])


def run_inputs_v2(workflow_id: str, content: str, **extra: Any) -> dict[str, Any]:
    return {CONTENT_INPUT_V2[workflow_id]: content, **extra}


__all__ = [
    "CANDLES",
    "DEFINITIONS",
    "DEFINITIONS_V2",
    "FLIGHTS",
    "FLIGHTS_V2",
    "FLIGHTS_XLSX",
    "PRODUCTS",
    "PRODUCTS_V2",
    "RATES",
    "TRADING_V2",
    "definition",
    "definition_v2",
    "plugin_refs",
    "run_inputs",
    "run_inputs_v2",
    "shared_plugins",
]
