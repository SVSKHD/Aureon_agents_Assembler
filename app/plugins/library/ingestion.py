"""Ingestion plugins: content (never a path) -> `Table`, schema inspection, column mapping,
dtype detection, timestamp normalisation and dataset validation.

The chat-attachment code (app/services/chat_attachments.py) renders spreadsheets as *text* for
Claude; it has no typed table parser, so these plugins do not duplicate it. The attachment
renderer itself is exposed unchanged by `document.spreadsheet.text`
(app/plugins/adapters/documents.py)."""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import math
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Literal

from pydantic import Field

from app.plugins.contract import Category, PluginContext, PluginError, Strict
from app.plugins.library.common import (
    cast_value,
    detect_dtype,
    fail,
    guard_xlsx,
    infer_and_cast,
    is_num,
    iso_local,
    iso_z,
    make,
    new_table,
    require_columns,
    safe_reason,
    safe_regex,
    to_datetime,
    unique_name,
    zone,
)
from app.plugins.library.types import (
    INGEST,
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    MAX_NAME_CHARS,
    MAX_ROWS,
    MAX_TEXT_CHARS,
    MAX_XLSX_BYTES,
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

# --- CSV ------------------------------------------------------------------------------------

_DELIMS = (",", ";", "\t", "|")


class CsvParseInput(Strict):
    text: str = Field(max_length=MAX_TEXT_CHARS, description="CSV content (decoded text)")


class CsvParseConfig(Strict):
    delimiter: Literal["auto", ",", ";", "\t", "|"] = "auto"
    header: bool = True
    infer_types: bool = True
    max_rows: int = Field(default=MAX_ROWS, ge=1, le=MAX_ROWS)


class CsvParseOutput(Strict):
    table: Table
    delimiter: str
    ragged_rows: int = Field(description="rows whose cell count differed from the header")
    truncated: bool


def _sniff_delimiter(text: str) -> str:
    """The candidate delimiter giving the most consistent multi-column split of the first lines."""
    lines = text[:65_536].splitlines()[:20]
    sample = "\n".join(lines)
    best, best_score = ",", (0, 0)
    for d in _DELIMS:
        try:
            widths = [len(r) for r in csv.reader(io.StringIO(sample), delimiter=d) if r]
        except csv.Error:
            continue
        if not widths or widths[0] < 2:
            continue
        score = (sum(1 for w in widths if w == widths[0]), widths[0])
        if score > best_score:
            best, best_score = d, score
    return best


def _header_names(raw: list[str]) -> list[str]:
    taken: set[str] = set()
    out = []
    for i, h in enumerate(raw):
        name = (h or "").strip()[:MAX_NAME_CHARS] or f"column_{i + 1}"
        out.append(unique_name(name, taken))
    return out


def parse_csv(ctx: PluginContext, inp: CsvParseInput, cfg: CsvParseConfig) -> CsvParseOutput:
    text = inp.text.removeprefix("\ufeff")
    if "\x00" in text:
        fail("binary_content", "CSV text contains NUL bytes")
    delim = _sniff_delimiter(text) if cfg.delimiter == "auto" else cfg.delimiter
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    names: list[str] | None = None
    rows: list[dict[str, Scalar]] = []
    ragged = 0
    truncated = False
    try:
        for raw in reader:
            if not raw or all(not c.strip() for c in raw):
                continue
            if any(len(c) > MAX_CELL_CHARS for c in raw):
                fail("cell_too_large", f"a cell is longer than {MAX_CELL_CHARS} characters")
            if names is None:
                if len(raw) > MAX_COLUMNS:
                    fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
                names = (
                    _header_names(raw)
                    if cfg.header
                    else [f"column_{i + 1}" for i in range(len(raw))]
                )
                if cfg.header:
                    continue
            if len(rows) >= cfg.max_rows:
                truncated = True
                break
            if len(raw) != len(names):
                ragged += 1
            rows.append({n: (raw[i] if i < len(raw) else None) for i, n in enumerate(names)})
    except csv.Error:
        fail("malformed_csv", f"CSV could not be read near line {reader.line_num}")
    columns = [Column(name=n, dtype="string") for n in names or []]
    if cfg.infer_types:
        columns = infer_and_cast(columns, rows)
    return CsvParseOutput(
        table=new_table(columns, rows), delimiter=delim, ragged_rows=ragged, truncated=truncated
    )


# --- Excel ----------------------------------------------------------------------------------


class ExcelParseInput(Strict):
    content_base64: str = Field(
        max_length=MAX_XLSX_BYTES * 4 // 3 + 64, description="the .xlsx file, base64"
    )


class ExcelParseConfig(Strict):
    sheet: str | None = Field(default=None, max_length=100, description="default: first sheet")
    header: bool = True
    infer_types: bool = True
    max_rows: int = Field(default=MAX_ROWS, ge=1, le=MAX_ROWS)
    max_cells: int = Field(default=2_000_000, ge=1, le=5_000_000)


class ExcelParseOutput(Strict):
    table: Table
    sheet: str
    sheet_names: list[str]
    truncated: bool


def decode_base64(data: str, max_bytes: int) -> bytes:
    try:
        raw = base64.b64decode("".join(data.split()), validate=True)
    except (binascii.Error, ValueError):
        fail("invalid_base64", "content is not valid base64")
    if not raw:
        fail("empty", "the file is empty")
    if len(raw) > max_bytes:
        fail("input_too_large", f"files are limited to {max_bytes} bytes")
    return raw


def _excel_cell(v: Any) -> Scalar:
    if v is None or isinstance(v, bool | int | str):
        if isinstance(v, str) and len(v) > MAX_CELL_CHARS:
            fail("cell_too_large", f"a cell is longer than {MAX_CELL_CHARS} characters")
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, datetime):
        return iso_local(v)  # Excel stores no zone: naive stays naive
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, time):
        return v.isoformat()
    if isinstance(v, timedelta):
        return v.total_seconds()
    return str(v)[:MAX_CELL_CHARS]


def parse_excel(
    ctx: PluginContext, inp: ExcelParseInput, cfg: ExcelParseConfig
) -> ExcelParseOutput:
    data = decode_base64(inp.content_base64, MAX_XLSX_BYTES)
    guard_xlsx(data)
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except Exception:
        fail("unreadable_xlsx", "the workbook could not be read")
    try:
        sheet_names = list(wb.sheetnames)
        title = cfg.sheet if cfg.sheet is not None else (sheet_names[0] if sheet_names else "")
        if title not in sheet_names:
            fail("unknown_sheet", "the workbook has no sheet with that name")
        ws = wb[title]
        names: list[str] | None = None
        rows: list[dict[str, Scalar]] = []
        cells = 0
        truncated = False
        for raw_row in ws.iter_rows(values_only=True):
            values = [_excel_cell(v) for v in raw_row]
            while values and (values[-1] is None or values[-1] == ""):
                values.pop()
            if not values:
                continue
            cells += len(values)
            if cells > cfg.max_cells:
                fail("too_many_cells", f"the sheet has more than {cfg.max_cells} cells")
            if names is None:
                if len(values) > MAX_COLUMNS:
                    fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
                names = (
                    _header_names(["" if v is None else str(v) for v in values])
                    if cfg.header
                    else [f"column_{i + 1}" for i in range(len(values))]
                )
                if cfg.header:
                    continue
            if len(rows) >= cfg.max_rows:
                truncated = True
                break
            if len(values) > len(names):
                fail("ragged_sheet", "a row has more cells than the header")
            rows.append({n: (values[i] if i < len(values) else None) for i, n in enumerate(names)})
    except PluginError:
        raise
    except Exception:
        fail("unreadable_xlsx", "the sheet could not be read")
    finally:
        wb.close()
    columns = [Column(name=n, dtype="unknown") for n in names or []]
    if cfg.infer_types:
        columns = infer_and_cast(columns, rows)
    return ExcelParseOutput(
        table=new_table(columns, rows), sheet=title, sheet_names=sheet_names, truncated=truncated
    )


# --- JSON -----------------------------------------------------------------------------------


class JsonParseInput(Strict):
    text: str = Field(max_length=MAX_TEXT_CHARS, description="JSON content")


class JsonParseConfig(Strict):
    shape: Literal["auto", "records", "columns"] = "auto"
    records_path: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+){0,7}$",
        description="dotted path to the array of records, e.g. 'data.flights'",
    )
    nested: Literal["flatten", "stringify", "error"] = "flatten"
    max_depth: int = Field(default=20, ge=1, le=64)
    infer_types: bool = True


class JsonParseOutput(Strict):
    table: Table
    shape: Literal["records", "columns"]


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _finite_float(s: str) -> float:
    f = float(s)
    if not math.isfinite(f):
        raise ValueError("number out of range")
    return f


def _depth(obj: Any, limit: int) -> None:
    stack: list[tuple[Any, int]] = [(obj, 1)]
    while stack:
        cur, d = stack.pop()
        if d > limit:
            fail("too_deep", f"JSON nesting deeper than {limit}")
        if isinstance(cur, dict):
            stack.extend((v, d + 1) for v in cur.values())
        elif isinstance(cur, list):
            stack.extend((v, d + 1) for v in cur)


def _flatten(rec: dict[str, Any], mode: str, prefix: str = "") -> dict[str, Scalar]:
    out: dict[str, Scalar] = {}
    for k, v in rec.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            if mode == "error":
                fail("nested_value", "records contain nested objects")
            if mode == "flatten":
                out.update(_flatten(v, mode, key + "."))
            else:
                out[key] = json.dumps(v, sort_keys=True, separators=(",", ":"))
        elif isinstance(v, list):
            if mode == "error":
                fail("nested_value", "records contain arrays")
            out[key] = json.dumps(v, sort_keys=True, separators=(",", ":"))
        else:
            out[key] = v
    return out


def parse_json(ctx: PluginContext, inp: JsonParseInput, cfg: JsonParseConfig) -> JsonParseOutput:
    try:
        doc = json.loads(inp.text, parse_constant=_reject_constant, parse_float=_finite_float)
    except RecursionError:
        fail("too_deep", "JSON nesting too deep")
    except ValueError:
        fail("malformed_json", "the content is not valid JSON")
    _depth(doc, cfg.max_depth)
    if cfg.records_path:
        for part in cfg.records_path.split("."):
            if not isinstance(doc, dict) or part not in doc:
                fail("path_not_found", "records_path does not exist in the document")
            doc = doc[part]
    shape = cfg.shape
    if shape == "auto":
        shape = "records" if isinstance(doc, list) else "columns"
    flat: list[dict[str, Scalar]] = []
    if shape == "records":
        if not isinstance(doc, list) or not all(isinstance(r, dict) for r in doc):
            fail("wrong_shape", "expected an array of objects")
        if len(doc) > MAX_ROWS:
            fail("too_many_rows", f"more than {MAX_ROWS} records")
        flat = [_flatten(r, cfg.nested) for r in doc]
    else:
        if not isinstance(doc, dict) or not all(isinstance(v, list) for v in doc.values()):
            fail("wrong_shape", "expected an object of equal-length arrays")
        lengths = {len(v) for v in doc.values()}
        if len(lengths) > 1:
            fail("wrong_shape", "column arrays differ in length")
        n = lengths.pop() if lengths else 0
        if n > MAX_ROWS:
            fail("too_many_rows", f"more than {MAX_ROWS} rows")
        flat = [_flatten({k: v[i] for k, v in doc.items()}, cfg.nested) for i in range(n)]
    order: dict[str, None] = {}
    for r in flat:
        for k in r:
            if k not in order:
                if not 1 <= len(k) <= MAX_NAME_CHARS:
                    fail("bad_column_name", f"keys must be 1..{MAX_NAME_CHARS} characters")
                order[k] = None
                if len(order) > MAX_COLUMNS:
                    fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
    rows: list[dict[str, Scalar]] = [{k: r.get(k) for k in order} for r in flat]
    for r in rows:
        for v in r.values():
            if isinstance(v, str) and len(v) > MAX_CELL_CHARS:
                fail("cell_too_large", f"a value is longer than {MAX_CELL_CHARS} characters")
    columns = [Column(name=k, dtype="unknown") for k in order]
    columns = (
        infer_and_cast(columns, rows)
        if cfg.infer_types
        else [Column(name=c.name, dtype=detect_dtype(r[c.name] for r in rows)) for c in columns]
    )
    return JsonParseOutput(table=new_table(columns, rows), shape=shape)


# --- schema inspection ----------------------------------------------------------------------


class ColumnProfile(Strict):
    name: str
    dtype: DType
    detected_dtype: DType
    non_null: int
    nulls: int
    distinct: int
    sample: list[Scalar]
    min: Scalar = None
    max: Scalar = None


class InspectOutput(Strict):
    row_count: int
    column_count: int
    columns: list[ColumnProfile]


def inspect_table(ctx: PluginContext, inp: TableInput, cfg: Strict) -> InspectOutput:
    t = inp.table
    profiles = []
    for c in t.columns:
        vals = [r.get(c.name) for r in t.rows]
        present = [v for v in vals if v is not None and v != ""]
        seen: dict[Any, None] = {}
        for v in present:
            seen.setdefault((type(v).__name__, v), None)
        sample = [v for _, v in list(seen)[:5]]
        nums = [v for v in present if is_num(v)]
        strs = [v for v in present if isinstance(v, str)]
        lo: Scalar = None
        hi: Scalar = None
        if nums and len(nums) == len(present):
            lo, hi = min(nums), max(nums)
        elif strs and len(strs) == len(present):
            lo, hi = min(strs), max(strs)
        profiles.append(
            ColumnProfile(
                name=c.name,
                dtype=c.dtype,
                detected_dtype=detect_dtype(vals),
                non_null=len(present),
                nulls=len(vals) - len(present),
                distinct=len(seen),
                sample=sample,
                min=lo,
                max=hi,
            )
        )
    return InspectOutput(row_count=len(t.rows), column_count=len(t.columns), columns=profiles)


# --- column mapping -------------------------------------------------------------------------

ColName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]


class MapColumnsConfig(Strict):
    select: list[ColName] | None = Field(
        default=None, max_length=MAX_COLUMNS, description="keep only these, in this order"
    )
    drop: list[ColName] = Field(default_factory=list, max_length=MAX_COLUMNS)
    rename: dict[ColName, ColName] = Field(default_factory=dict, max_length=MAX_COLUMNS)


def map_columns(ctx: PluginContext, inp: TableInput, cfg: MapColumnsConfig) -> TableOutput:
    t = inp.table
    require_columns(t, [*(cfg.select or []), *cfg.drop, *cfg.rename])
    keep = list(cfg.select) if cfg.select is not None else t.names
    if len(set(keep)) != len(keep):
        fail("duplicate_column", "select lists a column twice")
    keep = [n for n in keep if n not in set(cfg.drop)]
    new_names = [cfg.rename.get(n, n) for n in keep]
    if len(set(new_names)) != len(new_names):
        fail("duplicate_column", "renaming would create duplicate column names")
    cols = [Column(name=cfg.rename.get(n, n), dtype=t.dtype(n)) for n in keep]
    rows: list[dict[str, Scalar]] = [
        {new: r.get(old) for old, new in zip(keep, new_names, strict=True)} for r in t.rows
    ]
    return TableOutput(table=new_table(cols, rows))


# --- dtype detection ------------------------------------------------------------------------


class DetectTypesConfig(Strict):
    columns: list[ColName] | None = Field(default=None, max_length=MAX_COLUMNS)
    cast: bool = True


class DetectTypesOutput(Strict):
    table: Table
    dtypes: dict[str, DType]


def detect_types(ctx: PluginContext, inp: TableInput, cfg: DetectTypesConfig) -> DetectTypesOutput:
    t = inp.table
    targets = cfg.columns if cfg.columns is not None else t.names
    require_columns(t, targets)
    rows = [dict(r) for r in t.rows]
    chosen = [c for c in t.columns if c.name in set(targets)]
    if cfg.cast:
        detected = {c.name: c for c in infer_and_cast(chosen, rows)}
    else:
        detected = {
            c.name: Column(name=c.name, dtype=detect_dtype(r.get(c.name) for r in rows))
            for c in chosen
        }
    cols = [detected.get(c.name, c) for c in t.columns]
    return DetectTypesOutput(
        table=new_table(cols, rows if cfg.cast else [dict(r) for r in t.rows]),
        dtypes={n: detected[n].dtype for n in targets},
    )


# --- timestamp normalisation ----------------------------------------------------------------


class DatetimeConfig(Strict):
    columns: list[ColName] = Field(min_length=1, max_length=50)
    timezone: str = Field(
        default="UTC", max_length=64, description="IANA zone of naive input timestamps"
    )
    epoch_unit: Literal["auto", "s", "ms", "us", "ns"] = "auto"
    format: str | None = Field(
        default=None,
        max_length=64,
        pattern=r"^[%A-Za-z0-9 :./\-_TZ,]+$",
        description="strptime format; default ISO-8601",
    )
    output: Literal["datetime", "date"] = "datetime"
    min_date: date = date(1990, 1, 1)
    max_date: date = date(2100, 1, 1)
    on_error: Literal["fail", "null"] = "fail"


class DatetimeOutput(Strict):
    table: Table
    converted: int
    nulls: int
    errors: list[Issue]


def normalize_datetimes(ctx: PluginContext, inp: TableInput, cfg: DatetimeConfig) -> DatetimeOutput:
    t = inp.table
    require_columns(t, cfg.columns)
    if cfg.min_date >= cfg.max_date:
        fail("invalid_config", "min_date must be before max_date")
    tz = zone(cfg.timezone)
    lo = datetime.combine(cfg.min_date, time(), UTC)
    hi = datetime.combine(cfg.max_date, time(), UTC)
    rows = [dict(r) for r in t.rows]
    converted = nulls = 0
    errors: list[Issue] = []
    for i, r in enumerate(rows):
        for c in cfg.columns:
            v = r.get(c)
            try:
                dt = to_datetime(v, tz=tz, unit=cfg.epoch_unit, lo=lo, hi=hi, fmt=cfg.format)
            except (ValueError, OverflowError) as exc:
                reason = safe_reason(exc, "unreadable timestamp")
                if cfg.on_error == "fail":
                    fail("bad_timestamp", f"row {i} column {c[:40]}: {reason}")
                if len(errors) < 100:
                    errors.append(
                        Issue(code="bad_timestamp", message=reason, row_index=i, column=c)
                    )
                r[c] = None
                nulls += 1
                continue
            if dt is None:
                r[c] = None
                nulls += 1
                continue
            r[c] = dt.astimezone(UTC).date().isoformat() if cfg.output == "date" else iso_z(dt)
            converted += 1
    new_dtype: DType = "date" if cfg.output == "date" else "datetime"
    cols = [Column(name=c.name, dtype=new_dtype) if c.name in cfg.columns else c for c in t.columns]
    return DatetimeOutput(
        table=new_table(cols, rows), converted=converted, nulls=nulls, errors=errors
    )


# --- dataset validation ---------------------------------------------------------------------


class RequiredRule(Strict):
    rule: Literal["required"]
    column: ColName


class UniqueRule(Strict):
    rule: Literal["unique"]
    columns: list[ColName] = Field(min_length=1, max_length=20)


class RangeRule(Strict):
    rule: Literal["range"]
    column: ColName
    min: float | None = None
    max: float | None = None


class RegexRule(Strict):
    rule: Literal["regex"]
    column: ColName
    pattern: str = Field(min_length=1, max_length=500)


class AllowedRule(Strict):
    rule: Literal["allowed"]
    column: ColName
    values: list[Scalar] = Field(min_length=1, max_length=1000)


class DtypeRule(Strict):
    rule: Literal["dtype"]
    column: ColName
    dtype: DType


Rule = Annotated[
    RequiredRule | UniqueRule | RangeRule | RegexRule | AllowedRule | DtypeRule,
    Field(discriminator="rule"),
]


class ValidateConfig(Strict):
    rules: list[Rule] = Field(min_length=1, max_length=100)
    max_issues: int = Field(default=1000, ge=1, le=10_000)


class RuleResult(Strict):
    index: int
    rule: str
    columns: list[str]
    failures: int


class ValidateOutput(Strict):
    valid: bool
    row_count: int
    issue_count: int
    issues: list[Issue]
    rules: list[RuleResult]


def _rule_failures(t: Table, rule: Any) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    if isinstance(rule, RequiredRule):
        for i, r in enumerate(t.rows):
            v = r.get(rule.column)
            if v is None or (isinstance(v, str) and not v.strip()):
                out.append((i, "missing value"))
    elif isinstance(rule, UniqueRule):
        seen: dict[tuple[Any, ...], int] = {}
        for i, r in enumerate(t.rows):
            key = tuple((type(r.get(c)).__name__, r.get(c)) for c in rule.columns)
            if key in seen:
                out.append((i, f"duplicate of row {seen[key]}"))
            else:
                seen[key] = i
    elif isinstance(rule, RangeRule):
        for i, r in enumerate(t.rows):
            v = r.get(rule.column)
            if v is None:
                continue
            if not is_num(v):
                out.append((i, "not a number"))
            elif (rule.min is not None and v < rule.min) or (rule.max is not None and v > rule.max):
                out.append((i, "out of range"))
    elif isinstance(rule, RegexRule):
        pat = safe_regex(rule.pattern)
        for i, r in enumerate(t.rows):
            v = r.get(rule.column)
            if v is None:
                continue
            s = v if isinstance(v, str) else str(v)
            pat.check(s)
            if not pat.compiled.fullmatch(s):
                out.append((i, "does not match the pattern"))
    elif isinstance(rule, AllowedRule):
        allowed = {(type(v).__name__, v) for v in rule.values}
        for i, r in enumerate(t.rows):
            v = r.get(rule.column)
            if v is not None and (type(v).__name__, v) not in allowed:
                out.append((i, "value not allowed"))
    elif isinstance(rule, DtypeRule):
        for i, r in enumerate(t.rows):
            v = r.get(rule.column)
            if v is None:
                continue
            try:
                cast_value(v, rule.dtype)
            except (ValueError, TypeError):
                out.append((i, f"not a valid {rule.dtype}"))
    return out


def validate_dataset(ctx: PluginContext, inp: TableInput, cfg: ValidateConfig) -> ValidateOutput:
    t = inp.table
    for rule in cfg.rules:
        require_columns(t, rule.columns if isinstance(rule, UniqueRule) else [rule.column])
    issues: list[Issue] = []
    results: list[RuleResult] = []
    total = 0
    for idx, rule in enumerate(cfg.rules):
        cols = rule.columns if isinstance(rule, UniqueRule) else [rule.column]
        failures = _rule_failures(t, rule)
        total += len(failures)
        results.append(
            RuleResult(index=idx, rule=rule.rule, columns=list(cols), failures=len(failures))
        )
        for row, msg in failures:
            if len(issues) >= cfg.max_issues:
                break
            issues.append(Issue(code=rule.rule, message=msg, row_index=row, column=cols[0]))
    return ValidateOutput(
        valid=total == 0, row_count=len(t.rows), issue_count=total, issues=issues, rules=results
    )


# --- specs ----------------------------------------------------------------------------------

_OPENPYXL = (("openpyxl", ">=3.1,<4"),)


def plugins() -> list[Any]:
    return [
        make(
            plugin_id="data.csv.parse",
            name="Parse CSV",
            description="Parse CSV text into a typed Table: delimiter sniffing (, ; tab |), "
            "header row, ragged-row count, optional dtype inference. Content only, never a path.",
            category=Category.ingestion,
            capabilities={"table.parse.csv"},
            input_model=CsvParseInput,
            config_model=CsvParseConfig,
            output_model=CsvParseOutput,
            handler=parse_csv,
            limits=INGEST,
            tests=("test_csv_parse_products", "test_csv_refusals"),
            tags={"table", "zero_token"},
            replaces_ai_purpose="unstructured_interpretation",
        ),
        make(
            plugin_id="data.excel.parse",
            name="Parse Excel workbook",
            description="Parse one sheet of a base64 .xlsx into a Table. openpyxl read-only with "
            "cached values only (formulas are never evaluated); refuses .xlsm/macros, legacy "
            "formats, encrypted files, DTDs, zip bombs, >50 sheets or too many cells.",
            category=Category.ingestion,
            capabilities={"table.parse.excel"},
            input_model=ExcelParseInput,
            config_model=ExcelParseConfig,
            output_model=ExcelParseOutput,
            handler=parse_excel,
            limits=INGEST,
            tests=("test_excel_parse_flights", "test_excel_refusals"),
            deps=_OPENPYXL,
            tags={"table", "zero_token"},
        ),
        make(
            plugin_id="data.json.parse",
            name="Parse JSON records",
            description="Parse JSON (array of records or object of equal-length arrays, "
            "optionally under a dotted path) into a Table. Plain json only; depth/size limits; "
            "NaN/Infinity refused; nested objects flattened to dotted columns.",
            category=Category.ingestion,
            capabilities={"table.parse.json"},
            input_model=JsonParseInput,
            config_model=JsonParseConfig,
            output_model=JsonParseOutput,
            handler=parse_json,
            limits=INGEST,
            tests=("test_json_parse_flights", "test_json_refusals"),
            tags={"table", "zero_token"},
        ),
        make(
            plugin_id="data.table.inspect",
            name="Inspect table schema",
            description="Profile every column: declared and detected dtype, nulls, distinct "
            "count, sample values, min and max.",
            category=Category.ingestion,
            capabilities={"table.inspect.schema"},
            input_model=TableInput,
            output_model=InspectOutput,
            handler=inspect_table,
            limits=TABLE_TO_SMALL,
            tests=("test_inspect_and_detect",),
            tags={"table"},
        ),
        make(
            plugin_id="data.table.map_columns",
            name="Select and rename columns",
            description="Select, drop, reorder and rename columns.",
            category=Category.transformation,
            capabilities={"table.map.columns"},
            input_model=TableInput,
            config_model=MapColumnsConfig,
            output_model=TableOutput,
            handler=map_columns,
            limits=TABLE,
            tests=("test_map_columns",),
            tags={"table"},
        ),
        make(
            plugin_id="data.table.detect_types",
            name="Detect and cast column types",
            description="Detect each column's dtype (integer, number, boolean, date, datetime, "
            "string) from its values and optionally cast the cells.",
            category=Category.ingestion,
            capabilities={"table.detect.dtypes"},
            input_model=TableInput,
            config_model=DetectTypesConfig,
            output_model=DetectTypesOutput,
            handler=detect_types,
            limits=TABLE,
            tests=("test_inspect_and_detect",),
            tags={"table"},
        ),
        make(
            plugin_id="data.datetime.normalize",
            name="Normalise timestamps to UTC",
            description="Convert timestamp columns (ISO strings, MT5 'YYYY.MM.DD HH:MM', a "
            "strptime format, or epoch s/ms/us/ns) to ISO-8601 UTC. Naive values are read in an "
            "explicit IANA zone; epoch units are detected only when exactly one lands inside "
            "the sanity window (default 1990..2100), so a wrong unit is refused, not guessed.",
            category=Category.ingestion,
            capabilities={"table.normalize.datetime"},
            input_model=TableInput,
            config_model=DatetimeConfig,
            output_model=DatetimeOutput,
            handler=normalize_datetimes,
            limits=TABLE,
            tests=("test_datetime_normalize", "test_datetime_epoch_refusals"),
            tags={"table", "time"},
        ),
        make(
            plugin_id="data.table.validate",
            name="Validate dataset",
            description="Check rules (required, unique, range, regex, allowed values, dtype) and "
            "return a report with per-rule failure counts and row-level issues.",
            category=Category.ingestion,
            capabilities={"table.validate"},
            input_model=TableInput,
            config_model=ValidateConfig,
            output_model=ValidateOutput,
            handler=validate_dataset,
            limits=TABLE_TO_SMALL,
            tests=("test_validate_dataset",),
            tags={"table", "quality"},
        ),
    ]
