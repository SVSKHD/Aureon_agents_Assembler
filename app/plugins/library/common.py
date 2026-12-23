"""Helpers shared by the built-in plugins: errors, column access, dtype detection, timestamps,
the regex guard, the .xlsx archive guard and the `PluginSpec` builder.

Nothing here touches the network, the filesystem, the database, settings or AI. Handlers stay
pure functions of (input, config)."""

from __future__ import annotations

import io
import math
import re
import zipfile
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from re import _parser as sre_parse  # type: ignore[attr-defined]  # stdlib parser: inspect only
from typing import Any, NoReturn, TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel

from app.plugins.contract import (
    Category,
    Determinism,
    ExecutionMode,
    NoConfig,
    PluginError,
    PluginSpec,
    Provenance,
    ResourceLimits,
    Security,
    SideEffect,
)
from app.plugins.library.types import (
    MAX_CELL_CHARS,
    MAX_ROWS,
    Column,
    DType,
    Scalar,
    Table,
)

TEST_FILE = "tests/test_plugins_library_unit.py"
# Every built-in is covered by these generic tests (parametrised over builtin_plugins()).
GENERIC_TESTS = (
    "test_contract_valid",
    "test_checksum_stable",
    "test_schema_roundtrip",
    "test_sample_executes",
    "test_determinism",
)


def fail(code: str, message: str = "") -> NoReturn:
    raise PluginError(code, message)


class DataFreeError(ValueError):
    """A ValueError whose message is fixed text written in this library (never a cell value),
    so it may appear in a PluginError message or an Issue. Any other exception text (from
    float(), strptime(), ...) can echo the value and is replaced by a fixed reason."""


def safe_reason(exc: BaseException, default: str) -> str:
    return str(exc)[:120] if isinstance(exc, DataFreeError) else default


# --- column access --------------------------------------------------------------------------


def require_columns(table: Table, names: Iterable[str]) -> None:
    known = set(table.names)
    missing = [n for n in names if n not in known]
    if missing:
        fail("unknown_column", f"unknown column(s): {', '.join(m[:40] for m in missing[:5])}")


def is_num(v: Any) -> TypeGuard[int | float]:
    return isinstance(v, int | float) and not isinstance(v, bool)


def to_float(v: Scalar) -> float | None:
    """A numeric cell as float; None for missing; numeric strings accepted."""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    s = v.strip().replace(",", "") if isinstance(v, str) else ""
    if not s:
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def clean_number(x: float | None, digits: int | None = None) -> float | int | None:
    """A finite float rounded (when asked), or None. Integral results stay floats."""
    if x is None or not math.isfinite(x):
        return None
    return round(x, digits) if digits is not None else x


def check_rows(n: int) -> None:
    if n > MAX_ROWS:
        fail("too_many_rows", f"the result would have {n} rows (max {MAX_ROWS})")


def new_table(columns: Sequence[Column], rows: list[dict[str, Scalar]]) -> Table:
    """Build an output table. Validation (bounds, unknown keys) runs here, so a plugin can
    never return a table that breaks the shared contract."""
    check_rows(len(rows))
    return Table(columns=list(columns), rows=rows)


def unique_name(base: str, taken: set[str]) -> str:
    name, i = base[:190] or "column", 2
    while name in taken:
        name = f"{base[:190]}_{i}"
        i += 1
    taken.add(name)
    return name


def with_columns(columns: Sequence[Column], new: Sequence[Column]) -> list[Column]:
    """`columns` with `new` appended (a same-named column is replaced in place)."""
    cols = list(columns)
    index = {c.name: i for i, c in enumerate(cols)}
    for c in new:
        if c.name in index:
            cols[index[c.name]] = c
        else:
            index[c.name] = len(cols)
            cols.append(c)
    return cols


# --- dtype detection ------------------------------------------------------------------------

_INT_RE = re.compile(r"^[+-]?\d{1,18}$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d{1,3})?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})?$")
_TRUE = {"true", "yes", "y"}
_FALSE = {"false", "no", "n"}


def _value_kind(v: Scalar) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    s = v.strip()
    if not s:
        return None
    low = s.lower()
    if low in _TRUE or low in _FALSE:
        return "boolean"
    digits = s.lstrip("+-")
    if digits.isdigit() and (len(digits) > 18 or (len(digits) > 1 and digits[0] == "0")):
        return "string"  # identifiers (leading zeros, > 18 digits) are not numbers
    if _INT_RE.match(s):
        return "integer"
    if _FLOAT_RE.match(s):
        return "number"
    if _DATE_RE.match(s) and _iso_ok(s):
        return "date"
    if _DT_RE.match(s) and _iso_ok(s):
        return "datetime"
    return "string"


def _iso_ok(s: str) -> bool:
    try:
        datetime.fromisoformat(s.replace(" ", "T", 1))
    except ValueError:
        return False
    return True


def detect_dtype(values: Iterable[Scalar]) -> DType:
    """The narrowest dtype every non-missing value fits (integer widens to number)."""
    kinds: set[str] = set()
    for v in values:
        k = _value_kind(v)
        if k is not None:
            kinds.add(k)
            if "string" in kinds:
                return "string"
    if not kinds:
        return "unknown"
    if kinds <= {"integer"}:
        return "integer"
    if kinds <= {"integer", "number"}:
        return "number"
    if len(kinds) == 1:
        only = next(iter(kinds))
        if only in ("boolean", "date", "datetime"):
            return only  # type: ignore[return-value]
    if kinds <= {"date", "datetime"}:
        return "datetime"
    return "string"


def cast_value(v: Scalar, dtype: DType) -> Scalar:
    """Cast one cell to `dtype`. Blank strings become None. Raises ValueError when it cannot."""
    if v is None:
        return None
    if isinstance(v, str) and not v.strip():
        return None
    if dtype == "string":
        return v if isinstance(v, str) else _str(v)
    if dtype == "integer":
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, int):
            return v
        if isinstance(v, float):
            if not v.is_integer():
                raise DataFreeError("not a whole number")
            return int(v)
        return int(v.strip())
    if dtype == "number":
        if isinstance(v, bool):
            raise DataFreeError("boolean is not a number")
        f = float(v.strip().replace(",", "")) if isinstance(v, str) else float(v)
        if not math.isfinite(f):
            raise DataFreeError("non-finite number")
        return f
    if dtype == "boolean":
        if isinstance(v, bool):
            return v
        if isinstance(v, int | float):
            if v in (0, 1):
                return bool(v)
            raise DataFreeError("not a boolean")
        low = v.strip().lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise DataFreeError("not a boolean")
    if dtype == "date":
        return datetime.fromisoformat(str(v).strip().replace(" ", "T", 1)).date().isoformat()
    if dtype == "datetime":
        return iso_local(datetime.fromisoformat(str(v).strip()))
    return v


def iso_local(dt: datetime) -> str:
    """Aware -> ISO UTC with Z. Naive stays naive (no zone is ever assumed here; normalise it
    with data.datetime.normalize and an explicit timezone)."""
    if dt.tzinfo is not None:
        return iso_z(dt)
    return dt.isoformat(timespec="microseconds" if dt.microsecond else "seconds")


def _str(v: Scalar) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return repr(v)
    return str(v)


def infer_and_cast(columns: list[Column], rows: list[dict[str, Scalar]]) -> list[Column]:
    """Detect each column's dtype from its values and cast the rows in place."""
    out: list[Column] = []
    for c in columns:
        dt = detect_dtype(r.get(c.name) for r in rows)
        if dt in ("unknown", "string"):
            out.append(Column(name=c.name, dtype="string" if dt == "string" else "unknown"))
            for r in rows:
                v = r.get(c.name)
                if isinstance(v, str) and not v.strip():
                    r[c.name] = None
            continue
        for r in rows:
            r[c.name] = cast_value(r.get(c.name), dt)
        out.append(Column(name=c.name, dtype=dt))
    return out


# --- timestamps -----------------------------------------------------------------------------

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
EPOCH_SCALE: dict[str, int] = {"s": 1, "ms": 1_000, "us": 1_000_000, "ns": 1_000_000_000}
_TZ_NAME = re.compile(r"^(UTC|[A-Za-z]+(?:[_-][A-Za-z]+)*(?:/[A-Za-z0-9_+-]+){1,2})$")
_EXTRA_FORMATS = (
    "%Y.%m.%d %H:%M:%S",  # MetaTrader 5 exports
    "%Y.%m.%d %H:%M",
    "%Y.%m.%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
)
_NUMERIC = re.compile(r"^[+-]?\d+(\.\d+)?$")


def zone(name: str) -> ZoneInfo:
    """An IANA zone by name. Names only: never a path."""
    if not _TZ_NAME.match(name) or ".." in name:
        fail("invalid_timezone", "timezone must be an IANA name like Europe/London or UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        fail("invalid_timezone", "unknown timezone")


def iso_z(dt: datetime) -> str:
    dt = dt.astimezone(UTC)
    spec = "microseconds" if dt.microsecond else "seconds"
    return dt.replace(tzinfo=None).isoformat(timespec=spec) + "Z"


def parse_iso(s: str, tz: ZoneInfo | Any) -> datetime:
    """ISO-8601 (or a known export format) -> aware datetime; naive input is read in `tz`."""
    text = s.strip()
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in _EXTRA_FORMATS:
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise DataFreeError("unrecognised timestamp") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def epoch_to_dt(value: int | float, unit: str) -> datetime:
    scale = EPOCH_SCALE[unit]
    if isinstance(value, int):
        micros = value * 1_000_000 // scale
    else:
        micros = round(value * 1_000_000 / scale)
    try:
        return EPOCH + timedelta(microseconds=micros)
    except OverflowError:
        raise DataFreeError("epoch value out of range") from None


def epoch_unit(value: int | float, lo: datetime, hi: datetime) -> str:
    """The one epoch unit (s, ms, us, ns) that puts `value` inside [lo, hi].

    Seconds read as milliseconds land in January 1970 (the MT5 bug); milliseconds read as
    seconds land tens of thousands of years ahead. Either is refused instead of guessed."""
    hits = []
    for unit in EPOCH_SCALE:
        try:
            dt = epoch_to_dt(value, unit)
        except ValueError:
            continue
        if lo <= dt <= hi:
            hits.append(unit)
    if len(hits) != 1:
        raise DataFreeError(
            "epoch value outside the plausible range for every unit"
            if not hits
            else "ambiguous epoch unit"
        )
    return hits[0]


def to_datetime(
    v: Scalar,
    *,
    tz: ZoneInfo | Any = UTC,
    unit: str = "auto",
    lo: datetime | None = None,
    hi: datetime | None = None,
    fmt: str | None = None,
) -> datetime | None:
    """A cell as an aware datetime (None for missing). Raises ValueError when unreadable or
    outside [lo, hi]."""
    lo = lo or datetime(1990, 1, 1, tzinfo=UTC)
    hi = hi or datetime(2100, 1, 1, tzinfo=UTC)
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        raise DataFreeError("boolean is not a timestamp")
    num: int | float | None = None
    if isinstance(v, int | float):
        num = v
    elif fmt is None and _NUMERIC.match(v.strip()) and len(v.strip().split(".")[0]) >= 9:
        num = float(v) if "." in v else int(v)
    if num is not None:
        dt = epoch_to_dt(num, epoch_unit(num, lo, hi) if unit == "auto" else unit)
    elif fmt is not None:
        dt = datetime.strptime(str(v).strip(), fmt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
    else:
        dt = parse_iso(str(v), tz)
    if not lo <= dt <= hi:
        raise DataFreeError("timestamp outside the allowed range")
    return dt


def to_date(d: date) -> str:
    return d.isoformat()


# --- regex guard ----------------------------------------------------------------------------

MAX_PATTERN_CHARS = 500
_REPEATS = {"MAX_REPEAT", "MIN_REPEAT"}
_ALL_REPEATS = _REPEATS | {"POSSESSIVE_REPEAT"}
# Longest text a pattern may scan, by its number of backtracking unbounded repeats: the
# worst case of a backtracking engine grows polynomially with len (degree ~ repeats + 1),
# so riskier patterns may scan less text. Nested/overlapping quantifiers are refused outright.
_TEXT_BUDGET = {0: 100_000, 1: 20_000, 2: 10_000}
_TEXT_BUDGET_MANY = 2_000
MAX_UNBOUNDED = 8
_FLAG_MAP = {"ignorecase": re.IGNORECASE, "multiline": re.MULTILINE, "dotall": re.DOTALL}


class SafePattern:
    def __init__(self, compiled: re.Pattern[str], max_text: int) -> None:
        self.compiled = compiled
        self.max_text = max_text

    def check(self, text: str) -> None:
        if len(text) > self.max_text:
            fail(
                "text_too_long_for_pattern",
                f"this pattern may scan at most {self.max_text} characters per item",
            )


def _walk(sub: Any, in_repeat: bool, counter: list[int]) -> None:
    for op, av in sub:
        name = str(op)
        if name in ("GROUPREF", "GROUPREF_EXISTS"):
            fail("unsafe_regex", "backreferences are not allowed")
        if name in _ALL_REPEATS:
            _lo, hi, inner = av
            repeating = hi > 1
            if repeating and in_repeat:
                fail("unsafe_regex", "nested quantifiers are not allowed")
            if name in _REPEATS and (hi == sre_parse.MAXREPEAT or hi > 64):
                counter[0] += 1
            _walk(inner, in_repeat or repeating, counter)
        elif name == "SUBPATTERN":
            _walk(av[-1], in_repeat, counter)
        elif name == "ATOMIC_GROUP":
            _walk(av, in_repeat, counter)
        elif name in ("ASSERT", "ASSERT_NOT"):
            _walk(av[1], in_repeat, counter)
        elif name == "BRANCH":
            alts = av[1]
            if in_repeat:
                firsts = []
                for alt in alts:
                    if not len(alt) or str(alt[0][0]) != "LITERAL":
                        fail(
                            "unsafe_regex",
                            "alternation inside a quantifier must start with "
                            "distinct literal characters",
                        )
                    firsts.append(alt[0][1])
                if len(set(firsts)) != len(firsts):
                    fail("unsafe_regex", "overlapping alternation inside a quantifier")
            for alt in alts:
                _walk(alt, in_repeat, counter)


def safe_regex(
    pattern: str, flags: Sequence[str] = (), *, need_groups: bool = False
) -> SafePattern:
    """Compile a user pattern only if it cannot backtrack catastrophically on bounded input."""
    if not pattern or len(pattern) > MAX_PATTERN_CHARS:
        fail("bad_regex", f"pattern must be 1..{MAX_PATTERN_CHARS} characters")
    bits = 0
    for f in flags:
        bits |= _FLAG_MAP[f]
    try:
        parsed = sre_parse.parse(pattern, bits)
        compiled = re.compile(pattern, bits)
    except (re.error, RecursionError, OverflowError):
        fail("bad_regex", "pattern does not compile")
    counter = [0]
    _walk(parsed, False, counter)
    if counter[0] > MAX_UNBOUNDED:
        fail(
            "unsafe_regex",
            f"at most {MAX_UNBOUNDED} unbounded quantifiers "
            "(possessive ones such as a++ do not count)",
        )
    if need_groups and not compiled.groupindex:
        fail("bad_regex", "pattern needs at least one named group (?P<name>...)")
    return SafePattern(compiled, _TEXT_BUDGET.get(counter[0], _TEXT_BUDGET_MANY))


# --- .xlsx archive guard --------------------------------------------------------------------

XLSX_MAX_MEMBERS = 2_000
XLSX_MAX_UNCOMPRESSED = 200_000_000
XLSX_MAX_RATIO = 200
XLSX_MAX_SHEETS = 50
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"


def guard_xlsx(data: bytes) -> None:
    """Refuse anything that is not a plain .xlsx before openpyxl sees it: macro-enabled
    workbooks (.xlsm/vbaProject.bin), binary/legacy formats, zip bombs (total size, member
    count, compression ratio), DTD/entity declarations, and too many sheets."""
    if not data.startswith(b"PK\x03\x04"):
        fail("unsupported_format", "not an .xlsx (OOXML zip) file")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        fail("unsupported_format", "corrupt .xlsx archive")
    with zf:
        infos = zf.infolist()
        if len(infos) > XLSX_MAX_MEMBERS:
            fail("xlsx_too_complex", "too many archive members")
        total = 0
        names = set()
        for info in infos:
            names.add(info.filename)
            total += info.file_size
            if (
                info.file_size > XLSX_MAX_RATIO * max(info.compress_size, 1)
                and info.file_size > 1_000_000
            ):
                fail("xlsx_zip_bomb", "a member expands far beyond its compressed size")
            if info.flag_bits & 0x1:
                fail("unsupported_format", "encrypted workbook")
        if total > XLSX_MAX_UNCOMPRESSED:
            fail("xlsx_zip_bomb", "the workbook expands beyond the allowed size")
        lowered = {n.lower() for n in names}
        if any(n.endswith("vbaproject.bin") for n in lowered):
            fail("macro_enabled", "macro-enabled workbooks are refused")
        if "[content_types].xml" not in lowered:
            fail("unsupported_format", "missing [Content_Types].xml")
        ctypes = zf.read("[Content_Types].xml")
        if b"macroEnabled" in ctypes or b"vbaProject" in ctypes:
            fail("macro_enabled", "macro-enabled workbooks are refused")
        if _XLSX_MIME.encode() not in ctypes:
            fail("unsupported_format", "not a standard .xlsx workbook")
        sheets = [n for n in lowered if n.startswith("xl/worksheets/") and n.endswith(".xml")]
        if len(sheets) > XLSX_MAX_SHEETS:
            fail("xlsx_too_complex", f"more than {XLSX_MAX_SHEETS} sheets")
        for info in infos:
            if info.filename.lower().endswith((".xml", ".rels", ".vml")):
                _scan_dtd(zf, info)


def _scan_dtd(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> None:
    """Refuse DTD/entity declarations anywhere in an XML member (comments may pad the prolog).
    Inside XML text a literal '<!' is always escaped, so this has no false positives."""
    tail = b""
    with zf.open(info) as fh:
        while chunk := fh.read(1 << 20):
            window = tail + chunk
            if b"<!DOCTYPE" in window or b"<!ENTITY" in window:
                fail("xlsx_unsafe_xml", "DTD/entity declarations are refused")
            tail = window[-16:]


# --- spec builder ---------------------------------------------------------------------------


def make(
    *,
    plugin_id: str,
    name: str,
    description: str,
    category: Category,
    capabilities: Iterable[str],
    input_model: type[BaseModel],
    output_model: type[BaseModel],
    handler: Callable[..., Any] | None,
    config_model: type[BaseModel] = NoConfig,
    limits: ResourceLimits,
    tests: Sequence[str] = (),
    wraps: str | None = None,
    deps: Sequence[tuple[str, str]] = (),
    side_effect: SideEffect = SideEffect.none,
    tags: Iterable[str] = (),
    replaces_ai_purpose: str | None = None,
    version: str = "1.0.0",
    source_ref: str | None = None,
    execution_mode: ExecutionMode = ExecutionMode.inproc,
    security: Security | None = None,
    idempotent: bool = True,
    retry_eligible: bool | None = None,
    determinism: Determinism = Determinism.deterministic,
) -> PluginSpec:
    ref = source_ref
    if ref is None and handler is not None:
        ref = f"{handler.__module__}:{handler.__qualname__}"
    test_names = (*GENERIC_TESTS, *tests) if handler is not None else tests
    return PluginSpec(
        plugin_id=plugin_id,
        name=name,
        description=description,
        version=version,
        category=category,
        capabilities=frozenset(capabilities),
        input_model=input_model,
        output_model=output_model,
        handler=handler,
        config_model=config_model,
        determinism=determinism,
        idempotent=idempotent,
        retry_eligible=idempotent if retry_eligible is None else retry_eligible,
        side_effect=side_effect,
        execution_mode=execution_mode,
        limits=limits,
        security=security or Security(),
        provenance=Provenance(
            source_ref=ref or "",
            dependencies=tuple(deps),
            test_refs=tuple(f"{TEST_FILE}::{t}" for t in test_names),
            wraps=wraps,
        ),
        tags=frozenset({"builtin", *tags}),
        replaces_ai_purpose=replaces_ai_purpose,
    )


__all__ = [
    "MAX_CELL_CHARS",
    "SafePattern",
    "cast_value",
    "check_rows",
    "clean_number",
    "detect_dtype",
    "epoch_unit",
    "fail",
    "guard_xlsx",
    "infer_and_cast",
    "is_num",
    "iso_z",
    "make",
    "new_table",
    "parse_iso",
    "require_columns",
    "safe_regex",
    "to_datetime",
    "to_float",
    "unique_name",
    "with_columns",
    "zone",
]
