"""Unit tests for the built-in plugin library (app/plugins/library, app/plugins/adapters).

Pure: no database, no network, no AI. Every in-process plugin runs through `run()`, which does
what the executor does around a handler: validate input and config with the declared models,
call the handler, check the output type, and round-trip the output through JSON and the
output model."""

from __future__ import annotations

import ast
import base64
import io
import json
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from pydantic import ValidationError

from app.agents.research import indicators, strategies
from app.plugins.adapters.future import future_contracts
from app.plugins.contract import (
    EXECUTABLE_STATES,
    CreationMethod,
    ExecutionMode,
    PluginContext,
    PluginError,
    SideEffect,
    contract_problems,
    source_checksum,
)
from app.plugins.library import builtin_plugins
from app.plugins.library.common import safe_regex
from app.plugins.library.types import CAPABILITIES, MAX_CELL_CHARS, Table

FIX = Path(__file__).parent / "fixtures" / "plugins"
ROOT = Path(__file__).resolve().parents[1]
# The Phase 2 1.0.0 versions. Phase 3 bumps (bounded regex 1.1.0, Freefall stop 1.1.0) are
# covered by tests/test_policy_regex_bounded.py and tests/test_policy_stop_scope_db.py.
SPECS = {s.plugin_id: s for s in builtin_plugins() if s.version == "1.0.0"}
PHASE3_BUMPS = {
    "text.regex.match@1.1.0",
    "text.extract.fields@1.1.0",
    "data.table.filter@1.1.0",
    "data.table.validate@1.1.0",
    "orch.freefall.task.cancel@1.1.0",
}
INPROC = sorted(pid for pid, s in SPECS.items() if s.handler is not None)


def run(pid: str, inp: dict[str, Any], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = SPECS[pid]
    assert spec.handler is not None
    i = spec.input_model.model_validate(inp)
    c = spec.config_model.model_validate(cfg or {})
    ctx = PluginContext(
        execution_id=uuid.UUID(int=1), correlation_id=uuid.UUID(int=2), plugin_ref=spec.ref
    )
    out = spec.handler(ctx, i, c)
    assert isinstance(out, spec.output_model)
    dumped = out.model_dump(mode="json")
    text = json.dumps(dumped, allow_nan=False, sort_keys=True)
    spec.output_model.model_validate(json.loads(text))
    return dumped


def refused(pid: str, inp: dict[str, Any], cfg: dict[str, Any] | None = None) -> str:
    with pytest.raises(PluginError) as e:
        run(pid, inp, cfg)
    return e.value.code


# --- fixtures -------------------------------------------------------------------------------

PRODUCTS_CSV = (FIX / "products.csv").read_text()
FLIGHTS_JSON = (FIX / "flights.json").read_text()
CANDLES_CSV = (FIX / "candles.csv").read_text()
PRODUCTS = run("data.csv.parse", {"text": PRODUCTS_CSV})["table"]
FLIGHTS = run("data.json.parse", {"text": FLIGHTS_JSON}, {"records_path": "flights"})["table"]
CANDLES = run("data.csv.parse", {"text": CANDLES_CSV})["table"]


def xlsx_bytes(table: dict[str, Any], *, title: str = "Flights", extra_sheets: int = 0) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = title
    names = [c["name"] for c in table["columns"]]
    ws.append(names)
    for r in table["rows"]:
        ws.append([r.get(n) for n in names])
    ws.append(["F1", "=1+1"] + [None] * (len(names) - 2))  # a formula: must not be evaluated
    for k in range(extra_sheets):
        wb.create_sheet(f"S{k}")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


TEXTS = [
    "Order ID: 1234  Status: shipped — see https://example.com/track?id=1234.",
    "order id: 1234 status: SHIPPED - see https://example.com/track?id=1234",
    "Contact sales@example.com or visit http://user:pw@bad.example/ (credentials)",
    "\uff26\uff55\uff4c\uff4c\uff57\uff49\uff44\uff54\uff48 text\u200b with zero-width"
    " and   spaces",
    "Nothing to see here",
]

PLACE_POINTS = [
    {"id": "a", "name": "Meenakshi Amman Temple", "lat": 9.9195, "lng": 78.1193},
    {"id": "b", "name": "Gandhi Museum", "lat": 9.9300, "lng": 78.1390},
    {"id": "c", "name": "Thirumalai Nayakkar Palace", "lat": 9.9149, "lng": 78.1238},
    {"id": "d", "name": "No location"},
]
MON_FRI_9_17 = {
    "weekday_text": ["Mo-Fr 09:00-17:00"],
    "periods": [
        {"open": {"day": d, "time": "09:00"}, "close": {"day": d, "time": "17:00"}}
        for d in range(1, 6)
    ],
}
PLACE_STOPS = [
    {"id": "s1", "day": "2030-03-01", "position": 0, "time": "10:00", "duration_min": 90,
     "lat": 9.9195, "lng": 78.1193, "name": "Temple"},
    {"id": "s2", "day": "2030-03-01", "position": 1, "time": "11:00", "duration_min": 30,
     "lat": 9.93, "lng": 78.139, "name": "Museum", "opening_hours": MON_FRI_9_17},
    {"id": "s3", "day": "2030-03-09", "position": 0, "name": "Later"},
    {"id": "s4", "day": "2030-03-02", "position": 0, "time": "10:00", "duration_min": 60,
     "lat": 9.93, "lng": 78.139, "name": "Museum again", "opening_hours": MON_FRI_9_17},
]  # fmt: skip

SAMPLES: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "data.csv.parse": ({"text": PRODUCTS_CSV}, {}),
    "data.excel.parse": ({"content_base64": b64(xlsx_bytes(FLIGHTS))}, {}),
    "data.json.parse": ({"text": FLIGHTS_JSON}, {"records_path": "flights"}),
    "data.table.inspect": ({"table": PRODUCTS}, {}),
    "data.table.map_columns": (
        {"table": PRODUCTS},
        {"select": ["sku", "price"], "rename": {"price": "unit_price"}},
    ),
    "data.table.detect_types": ({"table": PRODUCTS}, {}),
    "data.datetime.normalize": ({"table": FLIGHTS}, {"columns": ["dep", "arr"]}),
    "data.table.validate": (
        {"table": PRODUCTS},
        {
            "rules": [
                {"rule": "required", "column": "qty"},
                {"rule": "unique", "columns": ["sku"]},
                {"rule": "range", "column": "price", "min": 0},
            ]
        },
    ),
    "data.table.filter": (
        {"table": PRODUCTS},
        {
            "where": {
                "all": [
                    {"column": "category", "op": "eq", "value": "toys"},
                    {"column": "price", "op": "lt", "value": 100},
                ]
            }
        },
    ),
    "data.table.sort": ({"table": PRODUCTS}, {"by": [{"column": "price", "descending": True}]}),
    "data.table.aggregate": (
        {"table": PRODUCTS},
        {
            "group_by": ["category"],
            "aggregations": [
                {"op": "count"},
                {"op": "sum", "column": "qty"},
                {"op": "mean", "column": "price"},
            ],
        },
    ),
    "data.table.dedupe": ({"table": PRODUCTS}, {}),
    "data.table.missing": ({"table": PRODUCTS}, {}),
    "data.table.transform": (
        {"table": PRODUCTS},
        {
            "ops": [
                {
                    "op": "arith",
                    "target": "value",
                    "left": {"column": "price"},
                    "operator": "*",
                    "right": {"column": "qty"},
                    "digits": 2,
                }
            ]
        },
    ),
    "data.table.join": ({"left": PRODUCTS, "right": PRODUCTS}, {"on": ["sku"]}),
    "data.units.normalize": (
        {"table": FLIGHTS, "rates": {"GBP": 1.27, "EUR": 1.08, "USD": 1.0}},
        {
            "conversions": [
                {
                    "kind": "currency",
                    "column": "price.amount",
                    "currency_column": "price.currency",
                    "to": "USD",
                    "target": "price_usd",
                },
                {"kind": "duration", "column": "duration", "target": "minutes"},
            ]
        },
    ),
    "analysis.compare.numeric": (
        {"table": PRODUCTS},
        {"comparisons": [{"left": "price", "baseline": 10}]},
    ),
    "analysis.stats.summary": ({"table": PRODUCTS}, {}),
    "analysis.rank": ({"table": PRODUCTS}, {"column": "price"}),
    "analysis.score.weighted": (
        {"table": PRODUCTS},
        {
            "criteria": [
                {"column": "price", "weight": 2, "direction": "lower_better"},
                {"column": "qty", "weight": 1},
            ]
        },
    ),
    "analysis.percent": (
        {"table": PRODUCTS},
        {"ops": [{"kind": "share_of_total", "column": "qty", "target": "pct"}]},
    ),
    "analysis.threshold": (
        {"table": PRODUCTS},
        {"rules": [{"name": "cheap", "column": "price", "op": "lt", "value": 50}]},
    ),
    "analysis.timeseries.resample": (
        {"table": CANDLES},
        {"interval": "4h", "ohlc": {}, "count_column": "bars"},
    ),
    "analysis.outliers": ({"table": PRODUCTS}, {"columns": ["price"]}),
    "text.normalize": ({"texts": TEXTS}, {"case": "casefold"}),
    "text.regex.match": ({"texts": TEXTS}, {"pattern": r"\d{4}", "mode": "findall"}),
    "text.extract.fields": (
        {"texts": TEXTS},
        {"pattern": r"(?i)order id:\s*(?P<order>\d+)\s+status:\s*(?P<status>\w+)"},
    ),
    "text.extract.urls": ({"texts": TEXTS}, {}),
    "text.keywords.match": ({"texts": TEXTS}, {"keywords": ["order", "status", "shipped"]}),
    "text.duplicates": ({"texts": TEXTS}, {"threshold": 0.5}),
    "report.json.result": (
        {"title": "Products", "metrics": {"rows": 8}, "tables": {"products": PRODUCTS}},
        {},
    ),
    "report.csv.export": ({"table": PRODUCTS}, {}),
    "report.excel.export": ({"sheets": [{"name": "Products", "table": PRODUCTS}]}, {}),
    "report.chart.data": ({"table": CANDLES}, {"kind": "candlestick", "x": "ts"}),
    "report.table.summary": ({"table": PRODUCTS}, {"title": "Products", "max_rows": 3}),
    "report.artifact.draft": ({"kind": "table", "title": "Products", "data": PRODUCTS}, {}),
    "research.indicators.compute": (
        {"candles": CANDLES},
        {"specs": ["ema:9", "rsi:14", "macd:12:26:9"]},
    ),
    "research.structure.detect": ({"candles": CANDLES}, {"k": 3}),
    "research.ohlc.validate": ({"candles": CANDLES}, {"interval_seconds": 3600}),
    "research.strategy.signals": (
        {"candles": CANDLES},
        {"strategy": "ema_cross", "params": {"fast": 5, "slow": 13}},
    ),
    "document.spreadsheet.text": (
        {"content_base64": b64(PRODUCTS_CSV.encode()), "media_type": "text/csv"},
        {},
    ),
    # Places (app/plugins/library/places.py, docs/50-places.md)
    "places.maps_url.parse": (
        {
            "url": "https://www.google.com/maps/place/Meenakshi+Amman+Temple/@9.91,78.11,17z/"
            "data=!3m1!4b1!4m6!3m5!1s0x3b00c58461cf6b4b:0x5a9a4c8e9bfb7d2c!8m2!3d9.9195045"
            "!4d78.1193418"
        },
        {},
    ),
    "places.geo.legs": ({"points": PLACE_POINTS}, {}),
    "places.route.order": ({"points": PLACE_POINTS, "start": {"lat": 9.92, "lng": 78.12}}, {}),
    "places.dedupe": (
        {
            "candidates": [
                {"id": "x", "name": "Meenakshi Amman Témple!", "lat": 9.91951, "lng": 78.11935}
            ],
            "existing": PLACE_POINTS,
        },
        {"radius_m": 75},
    ),
    "places.trip.conflicts": (
        {"start_date": "2030-03-01", "end_date": "2030-03-02", "stops": PLACE_STOPS},
        {},
    ),
    "places.hours.check": (
        {"opening_hours": MON_FRI_9_17, "day": "2030-03-04", "time": "10:00", "duration_min": 60},
        {},
    ),
    "places.candidates.filter": (
        {
            "candidates": [
                {
                    "key": "c1",
                    "name": "Kazimar Big Mosque",
                    "lat": 9.9139,
                    "lng": 78.1176,
                    "rating": 4.4,
                    "rating_count": 30000,
                },
                {"key": "c2", "name": "Far Away Fort", "lat": 10.9, "lng": 78.1, "rating": 4.9},
                {"key": "c3", "name": "Meenakshi Amman Temple", "lat": 9.9195, "lng": 78.1193},
            ],
            "exclude": PLACE_POINTS,
            "center": {"lat": 9.92, "lng": 78.12},
        },
        {"radius_km": 15},
    ),
    "places.schedule.suggest": (
        {
            "start_date": "2030-03-01",
            "end_date": "2030-03-02",
            "stops": PLACE_STOPS,
            "wants": [None, MON_FRI_9_17],
        },
        {"duration_min": 60},
    ),
}


# --- generic contract tests -----------------------------------------------------------------


def test_builtin_ids_unique_and_deterministic() -> None:
    a = [s.ref for s in builtin_plugins()]
    b = [s.ref for s in builtin_plugins()]
    assert a == b
    assert len(a) == len(set(a))
    assert {r for r in a if not r.endswith("@1.0.0")} == PHASE3_BUMPS


def test_every_inproc_plugin_has_a_sample() -> None:
    assert sorted(SAMPLES) == INPROC


@pytest.mark.parametrize("pid", sorted(SPECS))
def test_contract_valid(pid: str) -> None:
    s = SPECS[pid]
    assert contract_problems(s) == []
    assert s.provenance.creation_method is CreationMethod.builtin
    assert s.provenance.source_ref
    assert s.provenance.test_refs
    assert s.ai_usage == "none"
    assert s.security.network.value == ("allowlist" if s.category == "integration" else "none")
    assert s.security.filesystem.value == "none"
    assert not s.security.secret_refs
    if s.handler is None:
        assert s.execution_mode is ExecutionMode.worker
    else:
        assert s.execution_mode is ExecutionMode.inproc
        assert s.determinism.value == "deterministic"
        assert s.side_effect in (SideEffect.none, SideEffect.artifact)
        assert s.provenance.source_ref == f"{s.handler.__module__}:{s.handler.__qualname__}"


@pytest.mark.parametrize("pid", sorted(SPECS))
def test_checksum_stable(pid: str) -> None:
    s = SPECS[pid]
    again = {x.plugin_id: x for x in builtin_plugins() if x.version == s.version}[pid]
    assert source_checksum(s) == source_checksum(s) == source_checksum(again)


def test_checksums_distinct() -> None:
    sums = [source_checksum(s) for s in SPECS.values()]
    assert len(set(sums)) == len(sums)


@pytest.mark.parametrize("pid", sorted(SPECS))
def test_schema_roundtrip(pid: str) -> None:
    schemas = SPECS[pid].schemas()
    assert json.loads(json.dumps(schemas)) == schemas
    for key in ("input", "output", "config"):
        assert schemas[key].get("additionalProperties") is False or "properties" not in schemas[key]


@pytest.mark.parametrize("pid", INPROC)
def test_sample_executes(pid: str) -> None:
    inp, cfg = SAMPLES[pid]
    out = run(pid, inp, cfg)
    assert out


@pytest.mark.parametrize("pid", INPROC)
def test_determinism(pid: str) -> None:
    """Same input twice -> byte-identical output; the handler never mutates its input."""
    inp, cfg = SAMPLES[pid]
    spec = SPECS[pid]
    assert spec.handler is not None
    i = spec.input_model.model_validate(inp)
    c = spec.config_model.model_validate(cfg)
    before = json.dumps(i.model_dump(mode="json"), sort_keys=True)
    outs = []
    for n in range(2):
        ctx = PluginContext(
            execution_id=uuid.uuid4(), correlation_id=uuid.uuid4(), plugin_ref=spec.ref
        )
        outs.append(json.dumps(spec.handler(ctx, i, c).model_dump(mode="json"), sort_keys=True))
        assert not ctx.side_effects and not ctx.artifact_refs
    assert outs[0] == outs[1]
    assert json.dumps(i.model_dump(mode="json"), sort_keys=True) == before
    assert outs[0] == json.dumps(run(pid, inp, cfg), sort_keys=True)


def test_capabilities_in_vocabulary() -> None:
    from app.plugins.library.places import PLACES_CAPABILITIES

    for s in [*SPECS.values(), *future_contracts()]:
        assert s.capabilities <= CAPABILITIES | PLACES_CAPABILITIES, s.plugin_id


def test_test_refs_resolve() -> None:
    names = {
        n.name for n in ast.parse(Path(__file__).read_text()).body if isinstance(n, ast.FunctionDef)
    }
    for s in [*SPECS.values(), *future_contracts()]:
        for ref in s.provenance.test_refs:
            path, _, func = ref.partition("::")
            assert path == "tests/test_plugins_library_unit.py"
            assert func.split("[")[0] in names, (s.plugin_id, ref)


_FORBIDDEN_IMPORTS = (
    "app.ai",
    "httpx",
    "requests",
    "urllib.request",
    "http.client",
    "aiohttp",
    "socket",
    "subprocess",
    "pickle",
    "marshal",
    "shelve",
    "yaml",
    "importlib",
    "anthropic",
    "websockets",
    "app.db",
    "sqlalchemy",
)
_FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "open"}


def _handler_modules() -> set[str]:
    mods = {s.handler.__module__ for s in SPECS.values() if s.handler is not None}
    return mods | {
        "app.plugins.library.common",
        "app.plugins.library.types",
        "app.plugins.adapters.orch_actions",
        "app.plugins.adapters.future",
    }


@pytest.mark.parametrize("module", sorted(_handler_modules()))
def test_no_ai_network_or_dynamic_code(module: str) -> None:
    tree = ast.parse((ROOT / (module.replace(".", "/") + ".py")).read_text())
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for n in names:
            assert not any(n == f or n.startswith(f + ".") for f in _FORBIDDEN_IMPORTS), n
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in _FORBIDDEN_CALLS, node.func.id


# --- ingestion ------------------------------------------------------------------------------


def test_csv_parse_products() -> None:
    out = run("data.csv.parse", {"text": PRODUCTS_CSV})
    t = out["table"]
    assert out["delimiter"] == ","
    assert [c["name"] for c in t["columns"]] == [
        "sku",
        "name",
        "category",
        "price",
        "qty",
        "updated",
    ]
    dtypes = {c["name"]: c["dtype"] for c in t["columns"]}
    assert dtypes == {
        "sku": "string",
        "name": "string",
        "category": "string",
        "price": "number",
        "qty": "integer",
        "updated": "date",
    }
    assert len(t["rows"]) == 8
    assert t["rows"][1]["qty"] is None
    assert t["rows"][4]["name"].startswith("=HYPERLINK")
    semi = run("data.csv.parse", {"text": "a;b\n1;2\n3;4\n"})
    assert semi["delimiter"] == ";" and semi["table"]["rows"] == [
        {"a": 1, "b": 2},
        {"a": 3, "b": 4},
    ]
    ragged = run("data.csv.parse", {"text": "a,b\n1\n2,3,4\n"}, {"infer_types": False})
    assert ragged["ragged_rows"] == 2
    dup = run("data.csv.parse", {"text": "x,x,\n1,2,3\n"})
    assert [c["name"] for c in dup["table"]["columns"]] == ["x", "x_2", "column_3"]
    trunc = run("data.csv.parse", {"text": PRODUCTS_CSV}, {"max_rows": 2})
    assert trunc["truncated"] and len(trunc["table"]["rows"]) == 2
    ids = run(
        "data.csv.parse",
        {
            "text": "id,zip,at\n12345678901234567890,0123,2026-01-05 10:00\n"
            "2,0456,2026-01-05T10:00:00+02:00\n"
        },
    )["table"]
    assert {c["name"]: c["dtype"] for c in ids["columns"]} == {
        "id": "string",
        "zip": "string",
        "at": "datetime",
    }
    assert ids["rows"][0] == {
        "id": "12345678901234567890",
        "zip": "0123",
        "at": "2026-01-05T10:00:00",
    }  # naive stays naive: no zone assumed
    assert ids["rows"][1]["at"] == "2026-01-05T08:00:00Z"
    bom = run("data.csv.parse", {"text": "\ufeffa\n1\n"})
    assert bom["table"]["columns"][0]["name"] == "a"


def test_csv_refusals() -> None:
    with pytest.raises(ValidationError):
        run("data.csv.parse", {"text": "a" * 10_000_001})
    assert refused("data.csv.parse", {"text": "a\n" + "x" * (MAX_CELL_CHARS + 1)}) == (
        "cell_too_large"
    )
    assert refused("data.csv.parse", {"text": ",".join(f"c{i}" for i in range(501))}) == (
        "too_many_columns"
    )
    assert refused("data.csv.parse", {"text": "a,b\n1,\x002\n"}) == "binary_content"
    with pytest.raises(ValidationError):
        run("data.csv.parse", {"path": "/etc/passwd"})


def test_excel_parse_flights() -> None:
    out = run("data.excel.parse", {"content_base64": b64(xlsx_bytes(FLIGHTS))})
    assert out["sheet"] == "Flights" and out["sheet_names"] == ["Flights"]
    rows = out["table"]["rows"]
    assert len(rows) == len(FLIGHTS["rows"]) + 1
    assert rows[0]["id"] == "BA117" and rows[0]["dep"] == FLIGHTS["rows"][0]["dep"]
    # The formula cell has no cached value: read as missing, never evaluated to 2.
    assert rows[-1]["id"] == "F1" and rows[-1]["route.from"] is None
    assert (
        refused("data.excel.parse", {"content_base64": b64(xlsx_bytes(FLIGHTS))}, {"sheet": "Nope"})
        == "unknown_sheet"
    )


def _rezip(
    data: bytes, extra: dict[str, bytes] | None = None, edit: dict[str, bytes] | None = None
) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for info in src.infolist():
            zf.writestr(info.filename, (edit or {}).get(info.filename, src.read(info.filename)))
        for name, body in (extra or {}).items():
            zf.writestr(name, body)
    return buf.getvalue()


def test_excel_refusals() -> None:
    good = xlsx_bytes(FLIGHTS)
    pid = "data.excel.parse"
    assert refused(pid, {"content_base64": "not base64!!"}) == "invalid_base64"
    assert refused(pid, {"content_base64": b64(b"%PDF-1.7 nope")}) == "unsupported_format"
    assert refused(pid, {"content_base64": b64(b"\xd0\xcf\x11\xe0legacy xls")}) == (
        "unsupported_format"
    )
    macro = _rezip(good, extra={"xl/vbaProject.bin": b"\x00" * 10})
    assert refused(pid, {"content_base64": b64(macro)}) == "macro_enabled"
    ct = zipfile.ZipFile(io.BytesIO(good)).read("[Content_Types].xml")
    xlsm = _rezip(
        good,
        edit={
            "[Content_Types].xml": ct.replace(
                b"sheet.main+xml",
                b'sheet.main+xml"/><Default Extension="bin" ContentType="'
                b"application/vnd.ms-office.vbaProject",
            )
        },
    )
    assert refused(pid, {"content_base64": b64(xlsm)}) == "macro_enabled"
    bomb = _rezip(good, extra={"xl/media/bomb.bin": b"\x00" * 30_000_000})
    assert len(bomb) < 1_000_000
    assert refused(pid, {"content_base64": b64(bomb)}) == "xlsx_zip_bomb"
    padded = (
        b'<?xml version="1.0"?>'
        + b"<!--"
        + b"x" * 10_000
        + b"-->"
        + (b'<!DOCTYPE x [<!ENTITY a "aaaa">]><workbook/>')
    )
    padded_dtd = _rezip(good, edit={"xl/workbook.xml": padded})
    assert refused(pid, {"content_base64": b64(padded_dtd)}) == "xlsx_unsafe_xml"
    dtd = _rezip(
        good,
        edit={
            "xl/workbook.xml": b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><workbook/>'
        },
    )
    assert refused(pid, {"content_base64": b64(dtd)}) == "xlsx_unsafe_xml"
    many = xlsx_bytes(FLIGHTS, extra_sheets=50)
    assert refused(pid, {"content_base64": b64(many)}) == "xlsx_too_complex"
    assert refused(pid, {"content_base64": b64(good)}, {"max_cells": 10}) == "too_many_cells"
    with pytest.raises(ValidationError):
        run(pid, {"content_base64": "A" * 13_400_000})


def test_json_parse_flights() -> None:
    out = run("data.json.parse", {"text": FLIGHTS_JSON}, {"records_path": "flights"})
    t = out["table"]
    names = [c["name"] for c in t["columns"]]
    assert names == [
        "id",
        "route.from",
        "route.to",
        "dep",
        "arr",
        "duration",
        "price.amount",
        "price.currency",
        "stops",
    ]
    assert out["shape"] == "records" and len(t["rows"]) == 6
    cols = run("data.json.parse", {"text": '{"a": [1, 2], "b": ["x", null]}'})
    assert cols["shape"] == "columns" and cols["table"]["rows"][1] == {"a": 2, "b": None}
    s = run("data.json.parse", {"text": '[{"a": {"b": [1, 2]}}]'}, {"nested": "stringify"})
    assert s["table"]["rows"][0]["a"] == '{"b":[1,2]}'


def test_json_refusals() -> None:
    pid = "data.json.parse"
    assert refused(pid, {"text": "{not json"}) == "malformed_json"
    assert refused(pid, {"text": '[{"a": NaN}]'}) == "malformed_json"
    assert refused(pid, {"text": '[{"a": 1e999}]'}) == "malformed_json"
    assert refused(pid, {"text": "[" * 30 + "]" * 30}) == "too_deep"
    assert refused(pid, {"text": "[" * 100_000 + "]" * 100_000}) == "too_deep"
    assert refused(pid, {"text": "[1, 2]"}) == "wrong_shape"
    assert refused(pid, {"text": '{"a": [1], "b": [1, 2]}'}) == "wrong_shape"
    assert refused(pid, {"text": "{}"}, {"records_path": "x.y"}) == "path_not_found"
    assert refused(pid, {"text": '[{"a": {"b": 1}}]'}, {"nested": "error"}) == "nested_value"
    with pytest.raises(ValidationError):
        run(pid, {"text": "[]"}, {"records_path": "../etc"})


def test_inspect_and_detect() -> None:
    out = run("data.table.inspect", {"table": PRODUCTS})
    price = next(c for c in out["columns"] if c["name"] == "price")
    assert out["row_count"] == 8 and price["min"] == -3 and price["max"] == 1200
    qty = next(c for c in out["columns"] if c["name"] == "qty")
    assert qty["nulls"] == 1
    raw = run("data.csv.parse", {"text": PRODUCTS_CSV}, {"infer_types": False})["table"]
    det = run("data.table.detect_types", {"table": raw})
    assert det["dtypes"]["price"] == "number" and det["dtypes"]["updated"] == "date"
    assert det["table"]["rows"][0]["qty"] == 10


def test_map_columns() -> None:
    out = run(
        "data.table.map_columns",
        {"table": PRODUCTS},
        {"select": ["sku", "price"], "rename": {"price": "unit_price"}},
    )["table"]
    assert [c["name"] for c in out["columns"]] == ["sku", "unit_price"]
    assert out["rows"][0] == {"sku": "A100", "unit_price": 9.99}
    assert refused("data.table.map_columns", {"table": PRODUCTS}, {"select": ["nope"]}) == (
        "unknown_column"
    )
    assert (
        refused("data.table.map_columns", {"table": PRODUCTS}, {"rename": {"sku": "name"}})
        == "duplicate_column"
    )


def test_datetime_normalize() -> None:
    out = run("data.datetime.normalize", {"table": FLIGHTS}, {"columns": ["dep", "arr"]})
    r0 = out["table"]["rows"][0]
    assert r0["dep"] == "2026-01-01T10:00:00Z" and r0["arr"] == "2026-01-01T18:25:00Z"
    tbl = {
        "columns": [{"name": "t"}],
        "rows": [
            {"t": 1767261600},
            {"t": 1767261600000},
            {"t": 1767261600000000},
            {"t": 1767261600000000000},
            {"t": "2026.01.01 10:00"},
            {"t": "2026-01-01 10:00:00"},
            {"t": None},
        ],
    }
    res = run(
        "data.datetime.normalize", {"table": tbl}, {"columns": ["t"], "timezone": "Europe/London"}
    )
    vals = [r["t"] for r in res["table"]["rows"]]
    assert vals[:6] == ["2026-01-01T10:00:00Z"] * 6 and vals[6] is None
    assert res["converted"] == 6 and res["nulls"] == 1
    ny = run(
        "data.datetime.normalize",
        {"table": {"columns": [{"name": "t"}], "rows": [{"t": "2026-07-01 09:00"}]}},
        {"columns": ["t"], "timezone": "America/New_York", "output": "datetime"},
    )
    assert ny["table"]["rows"][0]["t"] == "2026-07-01T13:00:00Z"
    d = run("data.datetime.normalize", {"table": tbl}, {"columns": ["t"], "output": "date"})
    assert d["table"]["rows"][0]["t"] == "2026-01-01"
    assert d["table"]["columns"][0]["dtype"] == "date"


def test_datetime_epoch_refusals() -> None:
    pid = "data.datetime.normalize"

    def one(v: Any, **cfg: Any) -> str:
        return refused(
            pid,
            {"table": {"columns": [{"name": "t"}], "rows": [{"t": v}]}},
            {"columns": ["t"], **cfg},
        )

    # Seconds read as milliseconds -> January 1970 (the MT5 bug): refused, not stored.
    assert one(1767261600, epoch_unit="ms") == "bad_timestamp"
    # Milliseconds read as seconds -> year ~58000: refused.
    assert one(1767261600000, epoch_unit="s") == "bad_timestamp"
    assert one(12345) == "bad_timestamp"  # no unit gives a plausible date
    assert one("yesterday") == "bad_timestamp"
    assert one(True) == "bad_timestamp"
    assert one("2026-01-01", timezone="../../etc/passwd") == "invalid_timezone"
    assert one("2026-01-01", timezone="Mars/Olympus") == "invalid_timezone"
    soft = run(
        pid,
        {"table": {"columns": [{"name": "t"}], "rows": [{"t": 5}, {"t": 1767261600}]}},
        {"columns": ["t"], "on_error": "null"},
    )
    assert soft["nulls"] == 1 and soft["errors"][0]["row_index"] == 0


def test_validate_dataset() -> None:
    out = run(
        "data.table.validate",
        {"table": PRODUCTS},
        {
            "rules": [
                {"rule": "required", "column": "qty"},
                {"rule": "unique", "columns": ["sku"]},
                {"rule": "range", "column": "price", "min": 0, "max": 1000},
                {"rule": "regex", "column": "sku", "pattern": r"[A-C]\d{3}"},
                {"rule": "allowed", "column": "category", "values": ["tools", "parts"]},
                {"rule": "dtype", "column": "updated", "dtype": "date"},
            ]
        },
    )
    failures = [r["failures"] for r in out["rules"]]
    assert failures == [1, 1, 2, 0, 3, 0]
    assert not out["valid"] and out["issue_count"] == 7
    ok = run(
        "data.table.validate",
        {"table": PRODUCTS},
        {"rules": [{"rule": "required", "column": "sku"}]},
    )
    assert ok["valid"]
    assert refused(
        "data.table.validate",
        {"table": PRODUCTS},
        {"rules": [{"rule": "regex", "column": "sku", "pattern": "(a+)+$"}]},
    ) == ("unsafe_regex")


def test_table_model_bounds() -> None:
    with pytest.raises(ValidationError):
        Table.model_validate({"columns": [{"name": "a"}], "rows": [{"b": 1}]})
    with pytest.raises(ValidationError):
        Table.model_validate({"columns": [{"name": "a"}, {"name": "a"}], "rows": []})
    with pytest.raises(ValidationError):
        Table.model_validate({"columns": [{"name": "a"}], "rows": [{"a": float("nan")}]})
    with pytest.raises(ValidationError):
        Table.model_validate({"columns": [{"name": "a"}], "rows": [{"a": "x" * 10_001}]})
    with pytest.raises(ValidationError):
        Table.model_validate({"columns": [{"name": "a"}], "rows": [{"a": [1]}]})
    with pytest.raises(ValidationError):
        Table.model_validate({"columns": [{"name": f"c{i}"} for i in range(501)], "rows": []})


# --- transformation -------------------------------------------------------------------------


def test_filter_rows() -> None:
    pid = "data.table.filter"
    out = run(pid, *SAMPLES[pid])
    assert [r["sku"] for r in out["table"]["rows"]] == ["C300", "C302"]
    q = {
        "any": [
            {"column": "name", "op": "eq", "value": "GIZMO", "case_sensitive": False},
            {"not": {"column": "qty", "op": "not_null"}},
        ]
    }
    out = run(pid, {"table": PRODUCTS}, {"where": q})
    assert [r["sku"] for r in out["table"]["rows"]] == ["A101", "C300", "C302"]
    rx = run(pid, {"table": PRODUCTS}, {"where": {"column": "sku", "op": "matches", "value": "^B"}})
    assert out["removed"] == 5 and rx["matched"] == 2
    inn = run(
        pid, {"table": PRODUCTS}, {"where": {"column": "qty", "op": "in", "value": [10, 2.0]}}
    )
    assert inn["matched"] == 3
    with pytest.raises(ValidationError):
        run(pid, {"table": PRODUCTS}, {"where": "price > 10"})
    with pytest.raises(ValidationError):
        run(pid, {"table": PRODUCTS}, {"where": {"column": "a", "op": "in", "value": 1}})
    deep: dict[str, Any] = {"column": "sku", "op": "not_null"}
    for _ in range(10):
        deep = {"not": deep}
    assert refused(pid, {"table": PRODUCTS}, {"where": deep}) == "predicate_too_deep"


def test_sort_rows() -> None:
    out = run(
        "data.table.sort",
        {"table": PRODUCTS},
        {"by": [{"column": "category"}, {"column": "price", "descending": True}]},
    )
    assert [r["sku"] for r in out["table"]["rows"]] == [
        "B200",
        "B201",
        "A101",
        "A100",
        "A100",
        "C301",
        "C300",
        "C302",
    ]
    nulls = run(
        "data.table.sort", {"table": PRODUCTS}, {"by": [{"column": "qty", "nulls": "first"}]}
    )["table"]["rows"]
    assert nulls[0]["sku"] == "A101" and nulls[1]["qty"] == 1


def test_aggregate() -> None:
    pid = "data.table.aggregate"
    out = run(pid, *SAMPLES[pid])["table"]
    assert out["rows"][0] == {
        "category": "tools",
        "count": 3,
        "sum_qty": 20,
        "mean_price": pytest.approx((9.99 + 19.5 + 9.99) / 3),
    }
    assert out["rows"][2]["sum_qty"] == 6
    med = run(
        pid,
        {"table": PRODUCTS},
        {
            "aggregations": [
                {"op": "median", "column": "price"},
                {"op": "max", "column": "name"},
                {"op": "count_distinct", "column": "category"},
            ]
        },
    )["table"]["rows"][0]
    assert med == {
        "median_price": pytest.approx(14.745),
        "max_name": "gizmo",
        "count_distinct_category": 3,
    }
    assert (
        refused(pid, {"table": PRODUCTS}, {"aggregations": [{"op": "sum", "column": "name"}]})
        == "not_numeric"
    )


def test_dedupe_products() -> None:
    out = run("data.table.dedupe", {"table": PRODUCTS})
    assert out["removed"] == 1 and out["duplicate_groups"] == 1
    by_name = run(
        "data.table.dedupe",
        {"table": PRODUCTS},
        {"keys": ["name"], "normalize_text": True, "keep": "last"},
    )
    skus = [r["sku"] for r in by_name["table"]["rows"]]
    assert "C300" not in skus and "C302" in skus and skus.count("A100") == 1


def test_missing_values() -> None:
    tbl = {
        "columns": [{"name": "a"}, {"name": "b"}],
        "rows": [
            {"a": 1, "b": "NA"},
            {"a": None, "b": "x"},
            {"a": 2, "b": " n/a "},
            {"a": 3, "b": "ok"},
        ],
    }
    out = run("data.table.missing", {"table": tbl})
    assert out["rows_with_missing"] == 3 and out["row_indexes"] == [0, 1, 2]
    assert [c["missing"] for c in out["columns"]] == [1, 2]


def test_transform_columns() -> None:
    out = run(
        "data.table.transform",
        {"table": PRODUCTS},
        {
            "ops": [
                {
                    "op": "arith",
                    "target": "value",
                    "left": {"column": "price"},
                    "operator": "*",
                    "right": {"column": "qty"},
                    "digits": 2,
                },
                {
                    "op": "arith",
                    "target": "per",
                    "left": {"column": "price"},
                    "operator": "/",
                    "right": {"const": 0},
                },
                {"op": "string", "column": "name", "fn": "collapse_whitespace"},
                {"op": "string", "column": "name", "fn": "upper", "target": "NAME"},
                {"op": "cast", "column": "qty", "to": "string"},
                {"op": "fill_null", "column": "qty", "value": "0"},
                {"op": "concat", "columns": ["sku", "category"], "separator": "/", "target": "key"},
                {"op": "round", "column": "price", "digits": 0},
            ]
        },
    )
    rows = out["table"]["rows"]
    assert rows[0]["value"] == 99.9 and rows[1]["value"] is None
    assert rows[3]["name"] == "Sprocket" and rows[3]["NAME"] == "SPROCKET"
    assert rows[1]["qty"] == "0" and rows[0]["qty"] == "10"
    assert rows[0]["key"] == "A100/tools" and rows[0]["price"] == 10
    assert all(r["per"] is None for r in rows)
    assert out["null_results"] == 1 + 8
    assert (
        refused(
            "data.table.transform",
            {"table": PRODUCTS},
            {"ops": [{"op": "cast", "column": "name", "to": "integer"}]},
        )
        == "cast_failed"
    )
    with pytest.raises(ValidationError):
        run(
            "data.table.transform",
            {"table": PRODUCTS},
            {"ops": [{"op": "eval", "code": "__import__('os')"}]},
        )


def test_join_tables() -> None:
    right = {
        "columns": [{"name": "category"}, {"name": "label"}],
        "rows": [{"category": "tools", "label": "Tools"}, {"category": "toys", "label": "Toys"}],
    }
    inner = run("data.table.join", {"left": PRODUCTS, "right": right}, {"on": ["category"]})
    assert inner["matched_left_rows"] == 6 and len(inner["table"]["rows"]) == 6
    left = run(
        "data.table.join", {"left": PRODUCTS, "right": right}, {"on": ["category"], "how": "left"}
    )
    assert len(left["table"]["rows"]) == 8 and left["table"]["rows"][3]["label"] is None
    self_join = run("data.table.join", *SAMPLES["data.table.join"])
    assert "name_right" in [c["name"] for c in self_join["table"]["columns"]]
    assert len(self_join["table"]["rows"]) == 10  # A100 twice on each side -> 4 rows


def test_units_normalize() -> None:
    out = run("data.units.normalize", *SAMPLES["data.units.normalize"])
    rows = out["table"]["rows"]
    assert rows[0]["price_usd"] == 660.4 and rows[2]["price_usd"] == 491.4
    assert [r["minutes"] for r in rows] == [445, 490, 650, 495, 485, 885]
    meas = {
        "columns": [{"name": "w"}, {"name": "l"}],
        "rows": [{"w": "2 kg", "l": 12}, {"w": 16, "l": "3 ft"}],
    }
    m = run(
        "data.units.normalize",
        {"table": meas},
        {
            "conversions": [
                {"kind": "weight", "column": "w", "from_unit": "oz", "to_unit": "g"},
                {"kind": "length", "column": "l", "from_unit": "in", "to_unit": "cm"},
            ]
        },
    )
    assert m["table"]["rows"] == [{"w": 2000.0, "l": 30.48}, {"w": 453.59237, "l": 91.44}]
    bad = {"columns": [{"name": "d"}], "rows": [{"d": "soon"}]}
    assert (
        refused(
            "data.units.normalize",
            {"table": bad},
            {"conversions": [{"kind": "duration", "column": "d"}]},
        )
        == "conversion_failed"
    )
    assert (
        refused(
            "data.units.normalize",
            *SAMPLES["data.units.normalize"][:1],
            {
                "conversions": [
                    {"kind": "currency", "column": "price.amount", "currency": "GBP", "to": "JPY"}
                ]
            },
        )
        == "unknown_currency"
    )


# --- analysis -------------------------------------------------------------------------------


def test_compare_numeric() -> None:
    out = run(
        "analysis.compare.numeric",
        {"table": PRODUCTS},
        {"comparisons": [{"left": "price", "right": "qty", "diff_name": "d", "pct_name": "p"}]},
    )["table"]["rows"]
    assert out[0]["d"] == pytest.approx(-0.01) and out[0]["p"] == pytest.approx(-0.1)
    assert out[1]["d"] is None
    base = run("analysis.compare.numeric", *SAMPLES["analysis.compare.numeric"])["table"]
    assert base["rows"][5]["price_pct_vs_10"] == 390.0


def test_stats_summary() -> None:
    out = run("analysis.stats.summary", {"table": PRODUCTS})
    price = next(c for c in out["columns"] if c["name"] == "price")
    assert price["count"] == 8 and price["min"] == -3 and price["max"] == 1200
    assert price["median"] == pytest.approx(14.745) and price["q1"] == pytest.approx(8.555)
    qty = next(c for c in out["columns"] if c["name"] == "qty")
    assert qty["nulls"] == 1 and qty["sum"] == 131


def test_rank_rows() -> None:
    def ranks(method: str) -> list[int | None]:
        t = run("analysis.rank", {"table": PRODUCTS}, {"column": "price", "method": method})
        return [r["rank"] for r in t["table"]["rows"]]

    assert ranks("dense") == [4, 3, 4, 5, 6, 2, 1, 2]
    assert ranks("min") == [5, 4, 5, 7, 8, 2, 1, 2]
    assert ranks("ordinal") == [5, 4, 6, 7, 8, 2, 1, 3]
    g = run(
        "analysis.rank",
        {"table": PRODUCTS},
        {"column": "price", "group_by": ["category"], "descending": False},
    )
    assert [r["rank"] for r in g["table"]["rows"]][-3:] == [1, 2, 1]


def test_weighted_score() -> None:
    out = run("analysis.score.weighted", *SAMPLES["analysis.score.weighted"])["table"]["rows"]
    best = min(out, key=lambda r: r["score_rank"])
    assert best["sku"] == "B200"
    assert all(0 <= r["score"] <= 1 for r in out)
    z = run(
        "analysis.score.weighted",
        {"table": PRODUCTS},
        {
            "criteria": [{"column": "qty", "weight": 1}],
            "normalize": "zscore",
            "missing": "skip",
            "include_components": True,
        },
    )["table"]["rows"]
    assert z[1]["score"] is None and z[1]["score_rank"] is None and "qty_norm" in z[0]


def test_percentages() -> None:
    out = run(
        "analysis.percent",
        {"table": PRODUCTS},
        {
            "ops": [
                {
                    "kind": "share_of_total",
                    "column": "qty",
                    "target": "share",
                    "group_by": ["category"],
                },
                {"kind": "ratio", "numerator": "qty", "denominator": "price", "target": "ratio"},
                {"kind": "change", "column": "price", "target": "chg"},
                {"kind": "apply_percent", "column": "price", "percent": 20, "target": "vat"},
            ]
        },
    )
    rows = out["table"]["rows"]
    assert rows[0]["share"] == 50.0 and rows[3]["share"] == pytest.approx(95.2381)
    assert rows[1]["chg"] == pytest.approx(95.1952) and rows[0]["chg"] is None
    assert rows[5]["vat"] == 9.8


def test_thresholds() -> None:
    out = run(
        "analysis.threshold",
        {"table": PRODUCTS},
        {
            "rules": [
                {"name": "cheap", "column": "price", "op": "lt", "value": 50},
                {"name": "stock_ok", "column": "qty", "op": "between", "value": 2, "value2": 50},
            ]
        },
    )
    assert out["rules"] == [
        {"name": "cheap", "passed": 7, "failed": 1},
        {"name": "stock_ok", "passed": 5, "failed": 3},
    ]
    assert out["rows_all_pass"] == 5
    with pytest.raises(ValidationError):
        run(
            "analysis.threshold",
            {"table": PRODUCTS},
            {"rules": [{"name": "x", "column": "price", "op": "between", "value": 1}]},
        )


def test_resample_ohlc() -> None:
    out = run("analysis.timeseries.resample", *SAMPLES["analysis.timeseries.resample"])["table"]
    rows = out["rows"]
    src = CANDLES["rows"]
    assert len(rows) == 18 and all(r["bars"] == 4 for r in rows)
    first = src[:4]
    assert rows[0] == {
        "ts": "2026-01-05T00:00:00Z",
        "open": first[0]["open"],
        "high": max(r["high"] for r in first),
        "low": min(r["low"] for r in first),
        "close": first[-1]["close"],
        "volume": sum(r["volume"] for r in first),
        "bars": 4,
    }
    day = run(
        "analysis.timeseries.resample",
        {"table": CANDLES},
        {"interval": "1d", "aggregations": {"close": "mean"}},
    )["table"]["rows"]
    assert [r["ts"] for r in day] == [
        "2026-01-05T00:00:00Z",
        "2026-01-06T00:00:00Z",
        "2026-01-07T00:00:00Z",
    ]
    week = run(
        "analysis.timeseries.resample",
        {"table": CANDLES},
        {"interval": "1w", "aggregations": {"close": "last"}},
    )["table"]["rows"]
    assert week == [{"ts": "2026-01-05T00:00:00Z", "close": src[-1]["close"]}]
    with pytest.raises(ValidationError):
        run("analysis.timeseries.resample", {"table": CANDLES}, {"interval": "5 minutes"})


def test_outliers() -> None:
    out = run("analysis.outliers", {"table": PRODUCTS}, {"columns": ["price", "qty"]})
    s = {x["column"]: x for x in out["summary"]}
    assert s["price"]["row_indexes"] == [6] and s["qty"]["row_indexes"] == [3]
    z = run(
        "analysis.outliers", {"table": PRODUCTS}, {"columns": ["price"], "method": "zscore", "z": 2}
    )
    assert z["summary"][0]["row_indexes"] == [6]
    assert out["table"]["rows"][1]["qty_outlier"] is None


# --- text -----------------------------------------------------------------------------------


def test_text_normalize() -> None:
    out = run("text.normalize", {"texts": TEXTS}, {"case": "casefold"})
    assert out["texts"][3] == "fullwidth text with zero-width and spaces"
    tbl = run("text.normalize", {"table": PRODUCTS}, {"column": "name", "target": "clean"})
    assert tbl["table"]["rows"][3]["clean"] == "Sprocket"
    assert refused("text.normalize", {"table": PRODUCTS}, {}) == "invalid_config"
    with pytest.raises(ValidationError):
        run("text.normalize", {"texts": ["a"], "table": PRODUCTS})


def test_regex_match() -> None:
    out = run("text.regex.match", {"texts": TEXTS}, {"pattern": r"\d{4}", "mode": "findall"})
    assert out["results"][0]["matches"] == ["1234", "1234"] and out["matched_count"] == 2
    full = run(
        "text.regex.match",
        {"table": PRODUCTS},
        {"column": "sku", "pattern": "[AB]\\d+", "mode": "fullmatch"},
    )
    assert [r["matched"] for r in full["table"]["rows"]] == [True] * 5 + [False] * 3
    pos = run("text.regex.match", {"texts": ["aaaa"]}, {"pattern": "a++b|a*+"})
    assert pos["results"][0]["matched"]


@pytest.mark.parametrize(
    "pattern",
    [
        "(a+)+$",
        "(a*)*b",
        "(a|aa)+$",
        "(ab|a)+$",
        "(.*)*",
        "(a)\\1",
        "x" * 501,
        "(unclosed",
        "a+b+c+d+e+f+g+h+i+j",
    ],
)
def test_regex_refusals(pattern: str) -> None:
    code = (
        refused("text.regex.match", {"texts": ["aaaa"]}, {"pattern": pattern})
        if len(pattern) <= 500
        else "too_long"
    )
    if len(pattern) > 500:
        with pytest.raises(ValidationError):
            run("text.regex.match", {"texts": ["a"]}, {"pattern": pattern})
    else:
        assert code in ("unsafe_regex", "bad_regex")


def test_regex_length_budget() -> None:
    assert safe_regex("abc").max_text == 100_000
    assert safe_regex(".*x.*").max_text == 10_000
    assert safe_regex("a+b+c+d+").max_text == 2_000
    assert refused("text.regex.match", {"texts": ["a" * 3000]}, {"pattern": "a+b+c+d+"}) == (
        "text_too_long_for_pattern"
    )


def test_extract_fields() -> None:
    out = run("text.extract.fields", *SAMPLES["text.extract.fields"])
    assert out["fields"] == ["order", "status"]
    assert out["results"][0] == [{"order": "1234", "status": "shipped"}]
    assert (
        out["results"][1] == [{"order": "1234", "status": "SHIPPED"}] and out["matched_count"] == 2
    )
    allm = run(
        "text.extract.fields",
        {"texts": ["a=1 b=2 c=3"]},
        {"pattern": r"(?P<k>[a-z])=(?P<v>\d)", "all_matches": True},
    )
    assert [m["k"] for m in allm["results"][0]] == ["a", "b", "c"]
    assert refused("text.extract.fields", {"texts": ["x"]}, {"pattern": "(\\d+)"}) == "bad_regex"


def test_extract_urls() -> None:
    out = run("text.extract.urls", {"texts": TEXTS})
    assert [u["url"] for u in out["results"][0]] == ["https://example.com/track?id=1234"]
    assert out["results"][2] == [] and out["rejected"] == 1  # credentials dropped
    texts = [
        "see (https://a.example/x) and ftp://f.example/y and http://999.1.1.1/ "
        "https://b.example:99999/ https://sub.example.org/p"
    ]
    res = run(
        "text.extract.urls", {"texts": texts}, {"allowed_domains": ["example.org", "a.example"]}
    )
    assert [u["url"] for u in res["results"][0]] == [
        "https://a.example/x",
        "https://sub.example.org/p",
    ]


def test_keywords() -> None:
    out = run(
        "text.keywords.match",
        {"texts": ["New York, new york! Newark", "york"]},
        {"keywords": ["new york", "york", "new"]},
    )
    assert out["results"][0]["counts"] == {"new york": 2}
    assert out["results"][1]["counts"] == {"york": 1}
    assert out["totals"] == {"new york": 2, "york": 1, "new": 0}
    regexy = run(
        "text.keywords.match",
        {"texts": ["a.b (x+)"]},
        {"keywords": ["(x+)", "a.b"], "whole_word": False},
    )
    assert regexy["results"][0]["matched"] == ["(x+)", "a.b"]


def test_text_duplicates() -> None:
    out = run("text.duplicates", {"texts": TEXTS}, {"threshold": 0.5})
    assert out["exact_groups"] == [[0, 1]]
    assert out["unique_count"] == 4 and out["near_checked"]
    near = run(
        "text.duplicates",
        {
            "texts": [
                "the quick brown fox jumps over the dog",
                "the quick brown fox jumps over the cat",
                "other",
            ]
        },
        {"threshold": 0.6},
    )
    assert [(p["a"], p["b"]) for p in near["near_pairs"]] == [(0, 1)]


# --- reporting ------------------------------------------------------------------------------


def test_json_result() -> None:
    out = run("report.json.result", *SAMPLES["report.json.result"])
    assert out["result"]["schema"] == "aureon.report.v1"
    assert json.loads(out["canonical_json"]) == out["result"]
    assert refused("report.json.result", {"title": "x", "data": {"a": float("inf")}}) == (
        "invalid_json"
    )


def test_csv_export_neutralizes() -> None:
    out = run("report.csv.export", {"table": PRODUCTS})
    lines = out["csv"].splitlines()
    assert lines[0] == "sku,name,category,price,qty,updated"
    assert lines[5].startswith("B201,\"'=HYPERLINK(")
    assert ",-3.0," in lines[5]  # a real negative number is not a formula
    assert out["neutralized_cells"] == 1
    evil = {
        "columns": [{"name": "a"}],
        "rows": [{"a": v} for v in ["+1+1", "-2+3", "@SUM(A1)", "\tx", "\rx", "-5", "ok"]],
    }
    res = run(
        "report.csv.export", {"table": evil}, {"include_header": False, "line_terminator": "\n"}
    )
    assert res["neutralized_cells"] == 5
    back = run("data.csv.parse", {"text": res["csv"]}, {"header": False, "infer_types": False})
    assert [r["column_1"] for r in back["table"]["rows"]] == [
        "'+1+1",
        "'-2+3",
        "'@SUM(A1)",
        "'\tx",
        "'\rx",
        "-5",
        "ok",
    ]


def test_excel_export_roundtrip() -> None:
    from openpyxl import load_workbook

    out = run(
        "report.excel.export",
        {
            "sheets": [
                {"name": "Products", "table": PRODUCTS},
                {"name": "Candles", "table": CANDLES},
            ]
        },
    )
    data = base64.b64decode(out["content_base64"])
    assert len(data) == out["size_bytes"] and out["neutralized_cells"] == 1
    wb = load_workbook(io.BytesIO(data))
    ws = wb["Products"]
    assert [c.value for c in ws[1]] == ["sku", "name", "category", "price", "qty", "updated"]
    cell = ws["B6"]
    assert cell.data_type == "s" and str(cell.value).startswith("'=HYPERLINK")
    assert ws["D6"].value == -3 and ws["E3"].value is None
    assert wb["Candles"].max_row == len(CANDLES["rows"]) + 1
    again = run(
        "report.excel.export",
        {
            "sheets": [
                {"name": "Products", "table": PRODUCTS},
                {"name": "Candles", "table": CANDLES},
            ]
        },
    )
    assert again["sha256"] == out["sha256"]
    odd = {"columns": [{"name": "a"}], "rows": [{"a": "bell\x07 and \ud800"}]}
    weird = run("report.excel.export", {"sheets": [{"name": "W", "table": odd}]})
    back = load_workbook(io.BytesIO(base64.b64decode(weird["content_base64"])))
    assert back["W"]["A2"].value == "bell\ufffd and \ufffd"
    parsed = run("data.excel.parse", {"content_base64": out["content_base64"]})
    assert parsed["table"]["rows"][0]["sku"] == "A100"
    with pytest.raises(ValidationError):
        run("report.excel.export", {"sheets": [{"name": "bad/name", "table": PRODUCTS}]})
    assert refused(
        "report.excel.export",
        {"sheets": [{"name": "a", "table": PRODUCTS}, {"name": "A", "table": PRODUCTS}]},
    ) == ("duplicate_sheet")


def test_chart_data() -> None:
    c = run(
        "report.chart.data",
        {"table": CANDLES},
        {"kind": "candlestick", "x": "ts", "max_points": 10},
    )
    assert c["truncated"] and c["point_count"] == 10 and len(c["candles"]) == 10
    assert c["candles"][-1]["close"] == CANDLES["rows"][-1]["close"]
    line = run(
        "report.chart.data",
        {"table": PRODUCTS},
        {"kind": "bar", "x": "sku", "series": ["price", "qty"]},
    )
    assert line["categories"][:2] == ["A100", "A101"] and line["series"][1]["data"][1] is None
    assert refused("report.chart.data", {"table": PRODUCTS}, {"kind": "line", "x": "sku"}) == (
        "invalid_config"
    )
    assert refused(
        "report.chart.data",
        {"table": CANDLES},
        {"kind": "candlestick", "x": "ts", "max_points": 5, "overflow": "fail"},
    ) == ("too_many_points")


def test_summary_table() -> None:
    out = run("report.table.summary", *SAMPLES["report.table.summary"])
    assert out["truncated"] and out["total_rows"] == 8 and len(out["rows"]) == 3
    assert out["markdown"].splitlines()[2].startswith("| sku | name |")
    pipe = {"columns": [{"name": "a"}], "rows": [{"a": "x|y\nz"}]}
    md = run("report.table.summary", {"table": pipe})["markdown"]
    assert "x\\|y z" in md


def test_artifact_draft() -> None:
    spec = SPECS["report.artifact.draft"]
    assert spec.side_effect is SideEffect.artifact and spec.idempotent
    out = run("report.artifact.draft", *SAMPLES["report.artifact.draft"])["artifact"]
    assert out["mime"] == "application/json" and json.loads(out["content"]) == PRODUCTS
    doc = run("report.artifact.draft", {"kind": "document", "title": " Notes ", "content": "# Hi"})[
        "artifact"
    ]
    assert doc["mime"] == "text/markdown" and doc["title"] == "Notes"
    assert (
        refused("report.artifact.draft", {"kind": "json", "title": "x", "content": "not json"})
        == "invalid_input"
    )
    assert refused("report.artifact.draft", {"kind": "json", "title": "x"}) == "invalid_input"
    with pytest.raises(ValidationError):  # pydantic refuses unpaired surrogates in str
        run("report.artifact.draft", {"kind": "document", "title": "x", "content": "bad \ud800"})
    assert (
        refused(
            "report.artifact.draft", {"kind": "json", "title": "x", "data": {"a": "é" * 600_000}}
        )
        == "output_too_large"
    )


# --- research adapters ----------------------------------------------------------------------


def _direct_frame() -> pd.DataFrame:
    df = pd.DataFrame(
        [{k: r[k] for k in ("open", "high", "low", "close", "volume")} for r in CANDLES["rows"]],
        dtype=float,
    )
    df.index = pd.DatetimeIndex(
        pd.to_datetime([r["ts"] for r in CANDLES["rows"]], utc=True), name="ts"
    )
    return df


def _same(a: list[Any], b: pd.Series) -> None:
    for x, y in zip(a, b.tolist(), strict=True):
        if pd.isna(y):
            assert x is None
        else:
            assert x == y


def test_indicators_equal_direct_calls() -> None:
    specs = ["ema:9", "sma:20", "rsi:14", "atr:14", "adx:14", "macd:12:26:9", "bb:20:2", "vwap"]
    out = run("research.indicators.compute", {"candles": CANDLES}, {"specs": specs})["table"]
    col = {c["name"]: [r[c["name"]] for r in out["rows"]] for c in out["columns"]}
    df = _direct_frame()
    _same(col["ema:9"], indicators.ema(df["close"], 9))
    _same(col["sma:20"], indicators.sma(df["close"], 20))
    _same(col["rsi:14"], indicators.rsi(df["close"], 14))
    _same(col["atr:14"], indicators.atr(df, 14))
    adx = indicators.adx(df, 14)
    _same(col["adx:14.adx"], adx["adx"])
    _same(col["adx:14.plus_di"], adx["plus_di"])
    m = indicators.macd(df["close"], 12, 26, 9)
    for k in ("macd", "signal", "hist"):
        _same(col[f"macd:12:26:9.{k}"], m[k])
    bb = indicators.bollinger(df["close"], 20, 2.0)
    for k in ("middle", "upper", "lower"):
        _same(col[f"bb:20:2.{k}"], bb[k])
    _same(col["vwap"], indicators.vwap(df, "UTC"))
    assert col["ts"][0] == "2026-01-05T00:00:00Z"
    pid = "research.indicators.compute"
    assert refused(pid, {"candles": CANDLES}, {"specs": ["foo:3"]}) == "invalid_spec"
    assert refused(pid, {"candles": CANDLES}, {"specs": ["macd:26:12:9"]}) == "invalid_spec"
    assert refused(pid, {"candles": CANDLES}, {"specs": ["ema:9", "ema:9"]}) == "invalid_spec"
    shuffled = {**CANDLES, "rows": list(reversed(CANDLES["rows"]))}
    assert refused(pid, {"candles": shuffled}, {"specs": ["ema:9"]}) == "unsorted_candles"


def test_structure_equals_direct_call() -> None:
    out = run("research.structure.detect", {"candles": CANDLES}, {"k": 3})["table"]["rows"]
    fr = indicators.structure(_direct_frame(), 3)
    _same([r["swing_high"] for r in out], fr["swing_high"])
    assert [r["trend"] for r in out] == fr["trend"].tolist()


def test_strategy_signals_equal_direct_call() -> None:
    from typing import get_args

    from app.plugins.adapters.research import StrategyConfig

    assert set(get_args(StrategyConfig.model_fields["strategy"].annotation)) == set(
        strategies.REGISTRY
    )
    for name in strategies.REGISTRY:
        out = run(
            "research.strategy.signals",
            {"candles": CANDLES},
            {"strategy": name, "params": {"fast": 5, "slow": 13}},
        )
        direct = strategies.REGISTRY[name](_direct_frame(), {"fast": 5, "slow": 13})
        assert [r["side"] for r in out["table"]["rows"]] == direct.side.tolist()
        assert out["buy_count"] + out["sell_count"] == len(out["signals"])
    assert refused(
        "research.strategy.signals",
        {"candles": CANDLES},
        {"strategy": "ema_cross", "params": {"fast": 20, "slow": 10}},
    ) == ("invalid_params")


def test_ohlc_validate() -> None:
    ok = run("research.ohlc.validate", {"candles": CANDLES}, {"interval_seconds": 3600})
    assert ok["valid"] and ok["issue_count"] == 0 and ok["candle_count"] == 72
    rows = [dict(r) for r in CANDLES["rows"][:6]]
    rows[1]["high"] = rows[1]["low"] - 1  # high below low and body
    rows[2]["low"] = max(rows[2]["open"], rows[2]["close"]) + 1
    rows[3]["ts"] = rows[2]["ts"]  # duplicate
    rows[4]["open"] = -1
    rows[5]["ts"] = "2026-01-05T09:00:00Z"  # gap of 3 bars after row 4
    rows.append({**rows[0], "ts": 1767600000})  # seconds: fine, but earlier -> non-monotonic
    rows.append({**rows[0], "ts": "1970-01-21T10:00:00Z"})  # the MT5 1970 symptom
    bad = run(
        "research.ohlc.validate", {"candles": {**CANDLES, "rows": rows}}, {"interval_seconds": 3600}
    )
    assert not bad["valid"]
    assert set(bad["counts"]) >= {
        "high_below_low",
        "high_below_body",
        "low_above_body",
        "duplicate_ts",
        "nonpositive_price",
        "gap",
        "non_monotonic_ts",
        "implausible_timestamp",
    }
    assert [g["missing_bars"] for g in bad["gaps"]] == [1, 4]


def test_document_spreadsheet_text() -> None:
    out = run("document.spreadsheet.text", *SAMPLES["document.spreadsheet.text"])
    assert out["rows"] == 9 and out["text"].startswith("## Table\nsku\tname")
    x = run(
        "document.spreadsheet.text",
        {
            "content_base64": b64(xlsx_bytes(FLIGHTS)),
            "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        },
    )
    assert x["text"].startswith("## Sheet: Flights")
    macro = _rezip(xlsx_bytes(FLIGHTS), extra={"xl/vbaProject.bin": b"x"})
    assert (
        refused(
            "document.spreadsheet.text",
            {
                "content_base64": b64(macro),
                "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            },
        )
        == "macro_enabled"
    )


# --- described (non-executable here) specs --------------------------------------------------


def test_orch_action_adapters() -> None:
    from app.orchestrator.actions import ACTIONS

    for name, action in ACTIONS.items():
        s = SPECS[f"orch.{name}"]
        assert s.handler is None and s.execution_mode is ExecutionMode.worker
        assert s.input_model is action.input_model
        assert s.idempotent == action.idempotent and s.retry_eligible == action.idempotent
        assert s.security.approval_required == action.approval_required
        assert s.security.permissions == action.scopes
        assert s.provenance.wraps == f"app.orchestrator.actions:ACTIONS[{name!r}]"
        expected = SideEffect.external_write if action.approval_required else SideEffect.none
        assert s.side_effect is expected
    assert "approval_exempt_stop" in SPECS["orch.freefall.task.cancel"].tags


def test_future_contracts() -> None:
    fut = future_contracts()
    assert [s.plugin_id for s in fut] == [
        "net.fetch",
        "net.browser.render",
        "html.extract",
        "gmail.search",
        "gmail.draft",
    ]
    assert not {s.plugin_id for s in fut} & set(SPECS)
    for s in fut:
        assert contract_problems(s) == [] and s.handler is None
        assert s.execution_mode is ExecutionMode.worker and "future" in s.tags
        assert source_checksum(s) == source_checksum(s)
    draft = next(s for s in fut if s.plugin_id == "gmail.draft")
    assert draft.security.approval_required and draft.side_effect is SideEffect.external_write
    assert not EXECUTABLE_STATES & {"draft"}


# --- places (docs/50-places.md) -----------------------------------------------------------


def test_places_maps_url_plugin() -> None:
    out = run("places.maps_url.parse", SAMPLES["places.maps_url.parse"][0])
    assert out["kind"] == "maps" and out["name"] == "Meenakshi Amman Temple"
    assert (out["lat"], out["lng"]) == (9.9195045, 78.1193418)  # !3d/!4d over the @ viewport
    assert out["cid"] == str(0x5A9A4C8E9BFB7D2C) and out["precision"] == "feature"
    short = run("places.maps_url.parse", {"url": "https://maps.app.goo.gl/AbCdEf123"})
    assert short["kind"] == "short" and short["name"] is None
    assert refused("places.maps_url.parse", {"url": "http://maps.google.com/?q=x"}) == (
        "url_not_allowed"
    )
    assert refused("places.maps_url.parse", {"url": "https://www.google.com/maps/dir/a/b"}) == (
        "unsupported_url"
    )


def test_places_geo_plugins() -> None:
    legs = run("places.geo.legs", {"points": PLACE_POINTS})["legs"]
    assert [(x["from_id"], x["to_id"]) for x in legs] == [("a", "b"), ("b", "c")]
    assert all(x["estimate"] and x["method"] == "haversine" for x in legs)
    order = run("places.route.order", SAMPLES["places.route.order"][0])["order"]
    assert order[-1] == "d" and sorted(order) == ["a", "b", "c", "d"]
    dup = run("places.dedupe", *SAMPLES["places.dedupe"])["items"]
    assert dup == [{"id": "x", "duplicate_of": "a"}]


def test_places_trip_plugins() -> None:
    kinds = {c["kind"] for c in run("places.trip.conflicts", SAMPLES["places.trip.conflicts"][0])[
        "conflicts"]}  # fmt: skip
    # 2030-03-01 is a Friday (overlap), 2030-03-02 a Saturday (the museum is closed)
    assert kinds == {"overlap", "outside_trip", "closed"}
    assert run("places.hours.check", SAMPLES["places.hours.check"][0]) == {"open": True}
    sat = {**SAMPLES["places.hours.check"][0], "day": "2030-03-09"}
    assert run("places.hours.check", sat) == {"open": False}
    kept = run("places.candidates.filter", *SAMPLES["places.candidates.filter"])
    assert [k["key"] for k in kept["kept"]] == ["c1"]
    assert kept["dropped"]["distance"] == 1 and kept["dropped"]["duplicate"] == 1
    slots = run("places.schedule.suggest", *SAMPLES["places.schedule.suggest"])["slots"]
    assert all(x["day"] in ("2030-03-01", "2030-03-02") for x in slots if x["day"])
