"""Reporting plugins: structured JSON result, CSV and Excel export (with formula-injection
neutralisation), chart-ready data, summary tables and artifact drafts.

Excel export writes a minimal SpreadsheetML package itself (zipfile + escaped XML, inline
strings only) instead of openpyxl's writer: openpyxl spools every worksheet through a temporary
file on disk and stamps the current time into the package, which would break both the
"no filesystem" declaration and determinism. The written files are read back with openpyxl in
the tests. Cells are never written as formulas (there is no <f> element in this writer).

`report.artifact.draft` only *describes* an artifact; the executor persists it (side effect
"artifact"). The plugin writes nothing itself."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import zipfile
from typing import Annotated, Any, Literal
from xml.sax.saxutils import escape

from pydantic import Field

from app.plugins.contract import Category, PluginContext, SideEffect, Strict
from app.plugins.library.common import fail, is_num, make, require_columns
from app.plugins.library.types import (
    MAX_NAME_CHARS,
    SMALL,
    TABLE,
    TABLE_TO_SMALL,
    Scalar,
    Table,
    TableInput,
)

ColName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]
ARTIFACT_MAX_BYTES = 1024 * 1024  # = app/api/v1/ai_artifacts.py ARTIFACT_MAX_BYTES
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


def neutralize(s: str) -> tuple[str, bool]:
    """OWASP CSV-injection rule: a text cell starting with = + - @ TAB or CR gets a leading
    apostrophe so spreadsheet software shows it as text. Plain numbers ("-5") are left alone:
    they cannot be formulas."""
    if s.startswith(_FORMULA_START) and not _PLAIN_NUMBER.match(s):
        return "'" + s, True
    return s, False


def _text(v: Scalar) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return v if isinstance(v, str) else repr(v) if isinstance(v, float) else str(v)


def _canonical(obj: Any) -> str:
    try:
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError):
        fail("invalid_json", "data is not finite, plain JSON")


def utf8(s: str) -> bytes:
    try:
        return s.encode()
    except UnicodeEncodeError:
        fail("invalid_text", "text contains unpaired surrogate code points")


# --- structured JSON result -----------------------------------------------------------------


class JsonResultInput(Strict):
    title: str = Field(min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=5000)
    metrics: dict[ColName, Scalar] = Field(default_factory=dict, max_length=200)
    tables: dict[ColName, Table] = Field(default_factory=dict, max_length=20)
    data: dict[str, Any] = Field(default_factory=dict)


class JsonResultOutput(Strict):
    result: dict[str, Any]
    canonical_json: str
    sha256: str
    size_bytes: int


def json_result(ctx: PluginContext, inp: JsonResultInput, cfg: Strict) -> JsonResultOutput:
    result = {
        "schema": "aureon.report.v1",
        "title": inp.title,
        "summary": inp.summary,
        "metrics": inp.metrics,
        "tables": {k: t.model_dump(mode="json") for k, t in inp.tables.items()},
        "data": inp.data,
    }
    text = _canonical(result)
    size = len(utf8(text))
    if size > 4_000_000:
        fail("output_too_large", "the result is larger than 4 MB")
    return JsonResultOutput(
        result=json.loads(text),
        canonical_json=text,
        sha256=hashlib.sha256(utf8(text)).hexdigest(),
        size_bytes=size,
    )


# --- CSV export -----------------------------------------------------------------------------


class CsvExportConfig(Strict):
    delimiter: Literal[",", ";", "\t", "|"] = ","
    include_header: bool = True
    line_terminator: Literal["\n", "\r\n"] = "\r\n"


class CsvExportOutput(Strict):
    csv: str
    row_count: int
    neutralized_cells: int
    mime: Literal["text/csv"] = "text/csv"


def export_csv(ctx: PluginContext, inp: TableInput, cfg: CsvExportConfig) -> CsvExportOutput:
    t = inp.table
    buf = io.StringIO()
    w = csv.writer(
        buf, delimiter=cfg.delimiter, lineterminator=cfg.line_terminator, quoting=csv.QUOTE_MINIMAL
    )
    count = 0

    def cells(values: list[Scalar]) -> list[str]:
        nonlocal count
        out = []
        for v in values:
            s = _text(v)
            if isinstance(v, str):
                s, hit = neutralize(s)
                count += hit
            out.append(s)
        return out

    names = t.names
    if cfg.include_header:
        w.writerow(cells(list(names)))
    for r in t.rows:
        w.writerow(cells([r.get(n) for n in names]))
    return CsvExportOutput(csv=buf.getvalue(), row_count=len(t.rows), neutralized_cells=count)


# --- Excel export ---------------------------------------------------------------------------

_SHEET_NAME = r"^[^\[\]:*?/\\']{1,31}$"
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
MAX_EXPORT_CELLS = 1_000_000


class SheetSpec(Strict):
    name: str = Field(pattern=_SHEET_NAME)
    table: Table


class ExcelExportInput(Strict):
    sheets: list[SheetSpec] = Field(min_length=1, max_length=20)


class ExcelExportConfig(Strict):
    include_header: bool = True
    freeze_header: bool = True


class ExcelExportOutput(Strict):
    content_base64: str
    mime: Literal["application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"] = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    size_bytes: int
    sha256: str
    neutralized_cells: int


def _col_letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, rem = divmod(i - 1, 26)
        s = chr(65 + rem) + s
    return s


def _xml_text(s: str) -> str:
    return escape(_XML_ILLEGAL.sub("\ufffd", s))


def _sheet_xml(t: Table, cfg: ExcelExportConfig) -> tuple[str, int]:
    count = 0
    names = t.names
    rows: list[list[Scalar]] = [list(names)] if cfg.include_header else []
    rows += [[r.get(n) for n in names] for r in t.rows]
    out = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    ]
    if cfg.freeze_header and cfg.include_header:
        out.append(
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" '
            'topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView>'
            "</sheetViews>"
        )
    out.append("<sheetData>")
    for ri, row in enumerate(rows, start=1):
        out.append(f'<row r="{ri}">')
        for ci, v in enumerate(row):
            ref = f"{_col_letter(ci)}{ri}"
            if v is None:
                continue
            if isinstance(v, bool):
                out.append(f'<c r="{ref}" t="b"><v>{int(v)}</v></c>')
            elif is_num(v):
                out.append(f'<c r="{ref}"><v>{_text(v)}</v></c>')
            else:
                s, hit = neutralize(str(v))
                count += hit
                out.append(
                    f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                    f"{_xml_text(s)}</t></is></c>"
                )
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out), count


_SML = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/xl/workbook.xml" ContentType="{_SML}.sheet.main+xml"/>'
    f'<Override PartName="/xl/styles.xml" ContentType="{_SML}.styles+xml"/>'
    "{sheets}</Types>"
)
_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/>'
    "</Relationships>"
)
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)


def export_excel(
    ctx: PluginContext, inp: ExcelExportInput, cfg: ExcelExportConfig
) -> ExcelExportOutput:
    names = [s.name for s in inp.sheets]
    if len({n.casefold() for n in names}) != len(names):
        fail("duplicate_sheet", "sheet names must be unique (case-insensitive)")
    cells = sum((len(s.table.rows) + 1) * max(len(s.table.columns), 1) for s in inp.sheets)
    if cells > MAX_EXPORT_CELLS:
        fail("too_many_cells", f"more than {MAX_EXPORT_CELLS} cells")
    parts: list[tuple[str, str]] = []
    neutralized = 0
    sheet_ct, wb_sheets, wb_rels = [], [], []
    for i, s in enumerate(inp.sheets, start=1):
        xml, n = _sheet_xml(s.table, cfg)
        neutralized += n
        parts.append((f"xl/worksheets/sheet{i}.xml", xml))
        sheet_ct.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="'
            'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        wb_sheets.append(
            f'<sheet name="{escape(s.name, {chr(34): "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>'
        )
        wb_rels.append(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/'
            f'officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
        )
    n_sheets = len(inp.sheets)
    wb_rels.append(
        f'<Relationship Id="rId{n_sheets + 1}" Type="http://schemas.openxmlformats.'
        'org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(wb_sheets)}</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(wb_rels)}</Relationships>"
    )
    files = [
        ("[Content_Types].xml", _CT.format(sheets="".join(sheet_ct))),
        ("_rels/.rels", _ROOT_RELS),
        ("xl/workbook.xml", workbook),
        ("xl/_rels/workbook.xml.rels", rels),
        ("xl/styles.xml", _STYLES),
        *parts,
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files:
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, text.encode())
    data = buf.getvalue()
    return ExcelExportOutput(
        content_base64=base64.b64encode(data).decode(),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        neutralized_cells=neutralized,
    )


# --- chart-ready data -----------------------------------------------------------------------


class CandleColumns(Strict):
    open: ColName = "open"
    high: ColName = "high"
    low: ColName = "low"
    close: ColName = "close"
    volume: ColName | None = "volume"


class ChartConfig(Strict):
    kind: Literal["line", "bar", "candlestick"]
    x: ColName
    series: list[ColName] = Field(default_factory=list, max_length=20)
    candles: CandleColumns = Field(default_factory=CandleColumns)
    title: str | None = Field(default=None, max_length=200)
    max_points: int = Field(default=5000, ge=1, le=50_000)
    overflow: Literal["fail", "tail"] = "tail"


class Series(Strict):
    name: str
    data: list[float | None]


class Candle(Strict):
    x: Scalar
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: float | None = None


class ChartOutput(Strict):
    kind: Literal["line", "bar", "candlestick"]
    title: str | None
    x: str
    categories: list[Scalar]
    series: list[Series]
    candles: list[Candle]
    point_count: int
    truncated: bool


def _f(v: Scalar) -> float | None:
    return float(v) if is_num(v) else None


def chart_data(ctx: PluginContext, inp: TableInput, cfg: ChartConfig) -> ChartOutput:
    t = inp.table
    if cfg.kind == "candlestick":
        c = cfg.candles
        need = [cfg.x, c.open, c.high, c.low, c.close] + ([c.volume] if c.volume else [])
    else:
        if not cfg.series:
            fail("invalid_config", f"{cfg.kind} charts need at least one series column")
        need = [cfg.x, *cfg.series]
    require_columns(t, need)
    rows = t.rows
    truncated = len(rows) > cfg.max_points
    if truncated:
        if cfg.overflow == "fail":
            fail("too_many_points", f"more than {cfg.max_points} points")
        rows = rows[-cfg.max_points :]
    cats = [r.get(cfg.x) for r in rows]
    series: list[Series] = []
    candles: list[Candle] = []
    if cfg.kind == "candlestick":
        c = cfg.candles
        candles = [
            Candle(
                x=r.get(cfg.x),
                open=_f(r.get(c.open)),
                high=_f(r.get(c.high)),
                low=_f(r.get(c.low)),
                close=_f(r.get(c.close)),
                volume=_f(r.get(c.volume)) if c.volume else None,
            )
            for r in rows
        ]
    else:
        series = [Series(name=s, data=[_f(r.get(s)) for r in rows]) for s in cfg.series]
    return ChartOutput(
        kind=cfg.kind,
        title=cfg.title,
        x=cfg.x,
        categories=cats,
        series=series,
        candles=candles,
        point_count=len(rows),
        truncated=truncated,
    )


# --- summary table --------------------------------------------------------------------------


class SummaryConfig(Strict):
    title: str | None = Field(default=None, max_length=200)
    columns: list[ColName] | None = Field(default=None, max_length=50)
    max_rows: int = Field(default=50, ge=1, le=1000)
    digits: int = Field(default=4, ge=0, le=12)


class SummaryOutput(Strict):
    title: str | None
    columns: list[str]
    rows: list[list[Scalar]]
    total_rows: int
    truncated: bool
    markdown: str


def _md(v: Scalar, digits: int) -> str:
    if isinstance(v, float):
        v = round(v, digits)
    s = _text(v).replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    return s[:200]


def summary_table(ctx: PluginContext, inp: TableInput, cfg: SummaryConfig) -> SummaryOutput:
    t = inp.table
    cols = cfg.columns if cfg.columns is not None else t.names[:50]
    require_columns(t, cols)
    shown = t.rows[: cfg.max_rows]
    rows = [
        [round(v, cfg.digits) if isinstance(v, float) else v for v in (r.get(c) for c in cols)]
        for r in shown
    ]
    lines = []
    if cfg.title:
        lines += [f"### {_md(cfg.title, cfg.digits)}", ""]
    lines.append("| " + " | ".join(_md(c, cfg.digits) for c in cols) + " |")
    lines.append("|" + "|".join(" --- " for _ in cols) + "|")
    lines += ["| " + " | ".join(_md(v, cfg.digits) for v in row) + " |" for row in rows]
    truncated = len(t.rows) > len(shown)
    if truncated:
        lines += ["", f"_{len(shown)} of {len(t.rows)} rows shown._"]
    return SummaryOutput(
        title=cfg.title,
        columns=list(cols),
        rows=rows,
        total_rows=len(t.rows),
        truncated=truncated,
        markdown="\n".join(lines),
    )


# --- artifact draft -------------------------------------------------------------------------

_MIME = {
    "json": "application/json",
    "table": "application/json",
    "chart": "application/json",
    "document": "text/markdown",
}


class ArtifactDraftInput(Strict):
    kind: Literal["json", "table", "chart", "document"]
    title: str = Field(min_length=1, max_length=200)
    content: str | None = Field(default=None, max_length=ARTIFACT_MAX_BYTES)
    data: dict[str, Any] | list[Any] | None = None


class ArtifactDraft(Strict):
    kind: Literal["json", "table", "chart", "document"]
    title: str
    content: str
    mime: str
    size_bytes: int
    sha256: str


class ArtifactDraftOutput(Strict):
    artifact: ArtifactDraft


def artifact_draft(ctx: PluginContext, inp: ArtifactDraftInput, cfg: Strict) -> ArtifactDraftOutput:
    if (inp.content is None) == (inp.data is None):
        fail("invalid_input", "give exactly one of content or data")
    if inp.content is not None:
        content = inp.content
        if inp.kind != "document":
            try:
                json.loads(content)
            except ValueError:
                fail("invalid_input", f"{inp.kind} artifacts carry JSON content")
    else:
        if inp.kind == "document":
            fail("invalid_input", "document artifacts carry text content")
        content = _canonical(inp.data)
    size = len(utf8(content))
    if size > ARTIFACT_MAX_BYTES:
        fail("output_too_large", f"artifacts are limited to {ARTIFACT_MAX_BYTES} bytes")
    return ArtifactDraftOutput(
        artifact=ArtifactDraft(
            kind=inp.kind,
            title=inp.title.strip(),
            content=content,
            mime=_MIME[inp.kind],
            size_bytes=size,
            sha256=hashlib.sha256(utf8(content)).hexdigest(),
        )
    )


# --- specs ----------------------------------------------------------------------------------


def plugins() -> list[Any]:
    R = Category.reporting
    return [
        make(
            plugin_id="report.json.result",
            name="Structured JSON result",
            description="Assemble title, summary, metrics, tables and data into a canonical "
            "JSON result (sorted keys, finite numbers) with its sha256.",
            category=R,
            capabilities={"report.json"},
            input_model=JsonResultInput,
            output_model=JsonResultOutput,
            handler=json_result,
            limits=TABLE_TO_SMALL,
            tests=("test_json_result",),
            tags={"report"},
        ),
        make(
            plugin_id="report.csv.export",
            name="Export CSV",
            description="Write a Table as CSV text. Text cells starting with = + - @ TAB CR "
            "are prefixed with an apostrophe (CSV/formula-injection neutralisation).",
            category=R,
            capabilities={"report.export.csv"},
            input_model=TableInput,
            config_model=CsvExportConfig,
            output_model=CsvExportOutput,
            handler=export_csv,
            limits=TABLE,
            tests=("test_csv_export_neutralizes",),
            tags={"report", "table"},
        ),
        make(
            plugin_id="report.excel.export",
            name="Export Excel workbook",
            description="Write up to 20 Tables as sheets of a deterministic .xlsx (base64): "
            "inline strings only, never formulas, formula-like text neutralised, frozen "
            "header, at most 1,000,000 cells.",
            category=R,
            capabilities={"report.export.excel"},
            input_model=ExcelExportInput,
            config_model=ExcelExportConfig,
            output_model=ExcelExportOutput,
            handler=export_excel,
            limits=TABLE,
            tests=("test_excel_export_roundtrip",),
            tags={"report", "table"},
        ),
        make(
            plugin_id="report.chart.data",
            name="Chart-ready data",
            description="Turn a Table into chart JSON: categories + numeric series for line/bar, "
            "or OHLC(V) candles for candlestick charts.",
            category=R,
            capabilities={"report.chart.data"},
            input_model=TableInput,
            config_model=ChartConfig,
            output_model=ChartOutput,
            handler=chart_data,
            limits=TABLE_TO_SMALL,
            tests=("test_chart_data",),
            tags={"report"},
        ),
        make(
            plugin_id="report.table.summary",
            name="Summary table",
            description="The first N rows of selected columns as rows and as an escaped "
            "Markdown table, with a truncation note.",
            category=R,
            capabilities={"report.table.summary"},
            input_model=TableInput,
            config_model=SummaryConfig,
            output_model=SummaryOutput,
            handler=summary_table,
            limits=TABLE_TO_SMALL,
            tests=("test_summary_table",),
            tags={"report"},
        ),
        make(
            plugin_id="report.artifact.draft",
            name="Draft an artifact",
            description="Describe an artifact (kind json, table, chart or document; title; "
            "content; mime) for the executor to persist as the run owner's artifact. Writes "
            "nothing itself.",
            category=R,
            capabilities={"report.artifact.draft"},
            input_model=ArtifactDraftInput,
            output_model=ArtifactDraftOutput,
            handler=artifact_draft,
            limits=SMALL,
            side_effect=SideEffect.artifact,
            tests=("test_artifact_draft",),
            tags={"report", "artifact"},
        ),
    ]
