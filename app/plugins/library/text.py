"""Text plugins: normalisation, guarded regex matching, named-field extraction, URL extraction
(validation only, never fetched), keyword matching and duplicate / near-duplicate detection.

Every text plugin takes either `texts` (a list of strings) or `table` plus `config.column`, and
returns per-item results aligned with the input. With a table it also returns the table with
the result added as column(s), so it chains into table plugins.

User patterns go through `safe_regex` (common.py): length cap, no backreferences, no nested or
overlapping quantifiers, at most 3 backtracking unbounded quantifiers, and a per-item length
budget that shrinks as the pattern gets riskier."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from app.plugins.contract import Category, PluginContext, Strict
from app.plugins.library.common import (
    fail,
    make,
    new_table,
    require_columns,
    safe_regex,
    with_columns,
)
from app.plugins.library.types import (
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    MAX_NAME_CHARS,
    MAX_TEXT_CHARS,
    MAX_TEXT_ITEM_CHARS,
    MAX_TEXT_ITEMS,
    TEXT,
    Column,
    DType,
    Scalar,
    Table,
)

ColName = Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]
TextItem = Annotated[str, Field(max_length=MAX_TEXT_ITEM_CHARS)]
Flag = Literal["ignorecase", "multiline", "dotall"]


class TextInput(Strict):
    texts: list[TextItem] | None = Field(default=None, max_length=MAX_TEXT_ITEMS)
    table: Table | None = None

    @model_validator(mode="after")
    def _one(self) -> TextInput:
        if (self.texts is None) == (self.table is None):
            raise ValueError("give exactly one of texts or table")
        return self


class TextConfig(Strict):
    column: ColName | None = Field(default=None, description="text column when input is a table")


def _items(inp: TextInput, column: str | None) -> list[str | None]:
    if inp.texts is not None:
        items: list[str | None] = list(inp.texts)
    else:
        assert inp.table is not None
        if column is None:
            fail("invalid_config", "config.column is required with a table")
        require_columns(inp.table, [column])
        items = [
            None if v is None else v if isinstance(v, str) else str(v)
            for v in (r.get(column) for r in inp.table.rows)
        ]
    if sum(len(s) for s in items if s) > MAX_TEXT_CHARS:
        fail("input_too_large", f"more than {MAX_TEXT_CHARS} characters of text")
    return items


def _table_with(inp: TextInput, new: dict[str, tuple[DType, list[Scalar]]]) -> Table | None:
    """The input table with columns {name: (dtype, values)} added/replaced."""
    if inp.table is None:
        return None
    t = inp.table
    cols = with_columns(t.columns, [Column(name=n, dtype=d) for n, (d, _) in new.items()])
    if len(cols) > MAX_COLUMNS:
        fail("too_many_columns", f"more than {MAX_COLUMNS} columns")
    rows = [dict(r) for r in t.rows]
    for name, (_, values) in new.items():
        for r, v in zip(rows, values, strict=True):
            r[name] = v[:MAX_CELL_CHARS] if isinstance(v, str) else v
    return new_table(cols, rows)


# --- normalisation --------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2028\u2029\ufeff]")


class NormalizeConfig(TextConfig):
    form: Literal["NFKC", "NFC", "none"] = "NFKC"
    case: Literal["none", "lower", "upper", "casefold"] = "none"
    collapse_whitespace: bool = True
    remove_control: bool = True
    target: ColName | None = Field(default=None, description="default: replace the column")


class NormalizeOutput(Strict):
    texts: list[str | None]
    changed: int
    table: Table | None = None


def normalize_text(s: str, cfg: NormalizeConfig) -> str:
    if cfg.form != "none":
        s = unicodedata.normalize(cfg.form, s)
    if cfg.remove_control:
        s = _CONTROL.sub("", s)
    if cfg.collapse_whitespace:
        s = " ".join(s.split())
    if cfg.case == "lower":
        s = s.lower()
    elif cfg.case == "upper":
        s = s.upper()
    elif cfg.case == "casefold":
        s = s.casefold()
    return s


def text_normalize(ctx: PluginContext, inp: TextInput, cfg: NormalizeConfig) -> NormalizeOutput:
    items = _items(inp, cfg.column)
    out = [None if s is None else normalize_text(s, cfg) for s in items]
    changed = sum(1 for a, b in zip(items, out, strict=True) if a != b)
    target = cfg.target or cfg.column or "text"
    return NormalizeOutput(
        texts=out, changed=changed, table=_table_with(inp, {target: ("string", list(out))})
    )


# --- regex matching -------------------------------------------------------------------------


class RegexConfig(TextConfig):
    pattern: str = Field(min_length=1, max_length=500)
    flags: list[Flag] = Field(default_factory=list, max_length=3)
    mode: Literal["search", "fullmatch", "findall"] = "search"
    max_matches: int = Field(default=100, ge=1, le=10_000)
    target: ColName = "matched"


class RegexResult(Strict):
    matched: bool
    matches: list[str]


class RegexOutput(Strict):
    results: list[RegexResult]
    matched_count: int
    table: Table | None = None


def regex_match(ctx: PluginContext, inp: TextInput, cfg: RegexConfig) -> RegexOutput:
    pat = safe_regex(cfg.pattern, cfg.flags)
    items = _items(inp, cfg.column)
    results = []
    for s in items:
        if s is None:
            results.append(RegexResult(matched=False, matches=[]))
            continue
        pat.check(s)
        if cfg.mode == "fullmatch":
            m = pat.compiled.fullmatch(s)
            found = [m.group(0)] if m else []
        elif cfg.mode == "search":
            m = pat.compiled.search(s)
            found = [m.group(0)] if m else []
        else:
            found = []
            for m in pat.compiled.finditer(s):
                found.append(m.group(0))
                if len(found) >= cfg.max_matches:
                    break
        results.append(RegexResult(matched=bool(found), matches=found))
    matched = [r.matched for r in results]
    return RegexOutput(
        results=results,
        matched_count=sum(matched),
        table=_table_with(inp, {cfg.target: ("boolean", list(matched))}),
    )


# --- field extraction -----------------------------------------------------------------------


class ExtractConfig(TextConfig):
    pattern: str = Field(
        min_length=1, max_length=500, description="named groups (?P<name>...) become fields"
    )
    flags: list[Flag] = Field(default_factory=list, max_length=3)
    all_matches: bool = False
    max_matches: int = Field(default=100, ge=1, le=10_000)
    column_prefix: str = Field(default="", max_length=40)


class ExtractOutput(Strict):
    results: list[list[dict[str, str | None]]]
    fields: list[str]
    matched_count: int
    table: Table | None = None


def extract_fields(ctx: PluginContext, inp: TextInput, cfg: ExtractConfig) -> ExtractOutput:
    pat = safe_regex(cfg.pattern, cfg.flags, need_groups=True)
    names = sorted(pat.compiled.groupindex, key=lambda n: pat.compiled.groupindex[n])
    items = _items(inp, cfg.column)
    results: list[list[dict[str, str | None]]] = []
    for s in items:
        found: list[dict[str, str | None]] = []
        if s is not None:
            pat.check(s)
            for m in pat.compiled.finditer(s):
                found.append({n: m.group(n) for n in names})
                if not cfg.all_matches or len(found) >= cfg.max_matches:
                    break
        results.append(found)
    new: dict[str, tuple[DType, list[Scalar]]] = {
        f"{cfg.column_prefix}{n}"[:MAX_NAME_CHARS]: (
            "string",
            [r[0][n] if r else None for r in results],
        )
        for n in names
    }
    return ExtractOutput(
        results=results,
        fields=names,
        matched_count=sum(1 for r in results if r),
        table=_table_with(inp, new),
    )


# --- URL extraction -------------------------------------------------------------------------

_URL_CANDIDATE = re.compile(r"(?i)\b(?:https?|ftp)://[^\s<>\"'`{}|\\^\[\]]{1,2000}")
_HOST = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_DOMAIN = Annotated[str, Field(pattern=r"^[a-z0-9.-]{1,253}$")]


Scheme = Literal["http", "https", "ftp"]


def _web_schemes() -> list[Scheme]:
    return ["http", "https"]


class UrlConfig(TextConfig):
    schemes: list[Scheme] = Field(default_factory=_web_schemes, min_length=1)
    allowed_domains: list[_DOMAIN] | None = Field(default=None, max_length=200)
    unique: bool = True
    max_per_item: int = Field(default=100, ge=1, le=1000)
    target: ColName = "urls"


class UrlInfo(Strict):
    url: str
    scheme: str
    host: str
    port: int | None
    path: str
    query: str


class UrlOutput(Strict):
    results: list[list[UrlInfo]]
    total: int
    rejected: int = Field(
        description="candidates dropped: bad host/port, credentials, scheme or domain not allowed"
    )
    table: Table | None = None


def _trim_url(u: str) -> str:
    while u and u[-1] in ".,;:!?'\"":
        u = u[:-1]
    while u.endswith(")") and u.count(")") > u.count("("):
        u = u[:-1]
    return u


def _check_url(u: str, cfg: UrlConfig) -> UrlInfo | None:
    try:
        parts = urlsplit(u)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in cfg.schemes or not host:
        return None
    if parts.username is not None or parts.password is not None:
        return None  # never pass on credentials embedded in a URL
    if not (_HOST.match(host) or _IPV4.match(host)):
        return None
    if _IPV4.match(host) and any(int(x) > 255 for x in host.split(".")):
        return None
    if cfg.allowed_domains is not None and not any(
        host == d or host.endswith("." + d) for d in cfg.allowed_domains
    ):
        return None
    return UrlInfo(
        url=u, scheme=parts.scheme.lower(), host=host, port=port, path=parts.path, query=parts.query
    )


def extract_urls(ctx: PluginContext, inp: TextInput, cfg: UrlConfig) -> UrlOutput:
    items = _items(inp, cfg.column)
    results: list[list[UrlInfo]] = []
    rejected = 0
    for s in items:
        found: list[UrlInfo] = []
        seen: set[str] = set()
        for m in _URL_CANDIDATE.finditer(s or ""):
            u = _trim_url(m.group(0))
            info = _check_url(u, cfg)
            if info is None:
                rejected += 1
                continue
            if cfg.unique and u in seen:
                continue
            seen.add(u)
            found.append(info)
            if len(found) >= cfg.max_per_item:
                break
        results.append(found)
    joined: list[Scalar] = [" ".join(i.url for i in r) or None for r in results]
    return UrlOutput(
        results=results,
        total=sum(len(r) for r in results),
        rejected=rejected,
        table=_table_with(inp, {cfg.target: ("string", joined)}),
    )


# --- keyword matching -----------------------------------------------------------------------

Keyword = Annotated[str, Field(min_length=1, max_length=100)]


class KeywordConfig(TextConfig):
    keywords: list[Keyword] = Field(min_length=1, max_length=500)
    case_sensitive: bool = False
    whole_word: bool = True
    target: ColName = "keywords_matched"


class KeywordResult(Strict):
    matched: list[str]
    counts: dict[str, int]


class KeywordOutput(Strict):
    results: list[KeywordResult]
    totals: dict[str, int]
    items_matched: int
    table: Table | None = None


def match_keywords(ctx: PluginContext, inp: TextInput, cfg: KeywordConfig) -> KeywordOutput:
    def norm(s: str) -> str:
        s = unicodedata.normalize("NFKC", s)
        return s if cfg.case_sensitive else s.casefold()

    lookup: dict[str, str] = {}
    for k in cfg.keywords:
        lookup.setdefault(norm(k), k)
    alts = "|".join(re.escape(k) for k in sorted(lookup, key=lambda x: (-len(x), x)))
    body = f"(?<!\\w)(?:{alts})(?!\\w)" if cfg.whole_word else f"(?:{alts})"
    rx = re.compile(body)  # escaped literals only: linear-time
    items = _items(inp, cfg.column)
    totals = dict.fromkeys(lookup.values(), 0)
    results = []
    for s in items:
        counts: dict[str, int] = {}
        for m in rx.finditer(norm(s or "")):
            kw = lookup[m.group(0)]
            counts[kw] = counts.get(kw, 0) + 1
        ordered = {k: counts[k] for k in lookup.values() if k in counts}
        for k, n in ordered.items():
            totals[k] += n
        results.append(KeywordResult(matched=list(ordered), counts=ordered))
    col: list[Scalar] = [", ".join(r.matched) or None for r in results]
    return KeywordOutput(
        results=results,
        totals=totals,
        items_matched=sum(1 for r in results if r.matched),
        table=_table_with(inp, {cfg.target: ("string", col)}),
    )


# --- duplicates -----------------------------------------------------------------------------

_WORD = re.compile(r"\w+")


class DuplicatesConfig(TextConfig):
    threshold: float = Field(default=0.8, gt=0, le=1, description="Jaccard similarity")
    shingle_size: int = Field(default=3, ge=1, le=10, description="words per shingle")
    near: bool = True
    max_near_items: int = Field(default=2000, ge=2, le=5000)
    max_pairs: int = Field(default=10_000, ge=1, le=100_000)


class NearPair(Strict):
    a: int
    b: int
    similarity: float


class DuplicatesOutput(Strict):
    exact_groups: list[list[int]]
    near_pairs: list[NearPair]
    unique_count: int
    near_checked: bool


def _shingles(words: list[str], k: int) -> frozenset[str]:
    if len(words) <= k:
        return frozenset({" ".join(words)}) if words else frozenset()
    return frozenset(" ".join(words[i : i + k]) for i in range(len(words) - k + 1))


def find_duplicates(ctx: PluginContext, inp: TextInput, cfg: DuplicatesConfig) -> DuplicatesOutput:
    items = _items(inp, cfg.column)
    words = [_WORD.findall(unicodedata.normalize("NFKC", s).casefold()) if s else [] for s in items]
    groups: dict[str, list[int]] = {}
    for i, w in enumerate(words):
        if items[i] is None:
            continue
        digest = hashlib.sha256(" ".join(w).encode()).hexdigest()
        groups.setdefault(digest, []).append(i)
    exact = [g for g in groups.values() if len(g) > 1]
    group_of = {i: gi for gi, g in enumerate(groups.values()) for i in g}
    pairs: list[NearPair] = []
    checked = cfg.near and len(items) <= cfg.max_near_items
    if checked:
        sh = [_shingles(w, cfg.shingle_size) for w in words]
        index: dict[str, list[int]] = {}
        for i, s in enumerate(sh):
            for x in s:
                index.setdefault(x, []).append(i)
        for i, s in enumerate(sh):
            if not s:
                continue
            cands = sorted({j for x in s for j in index[x] if j > i})
            for j in cands:
                if group_of.get(i) == group_of.get(j):
                    continue
                sim = len(s & sh[j]) / len(s | sh[j])
                if sim >= cfg.threshold:
                    pairs.append(NearPair(a=i, b=j, similarity=round(sim, 6)))
                    if len(pairs) >= cfg.max_pairs:
                        break
            if len(pairs) >= cfg.max_pairs:
                break
    return DuplicatesOutput(
        exact_groups=exact, near_pairs=pairs, unique_count=len(groups), near_checked=checked
    )


# --- specs ----------------------------------------------------------------------------------


def plugins() -> list[Any]:
    X = Category.text
    return [
        make(
            plugin_id="text.normalize",
            name="Normalise text",
            description="Unicode NFKC/NFC, control/zero-width removal, whitespace collapse and "
            "case folding over a text list or a table column.",
            category=X,
            capabilities={"text.normalize"},
            input_model=TextInput,
            config_model=NormalizeConfig,
            output_model=NormalizeOutput,
            handler=text_normalize,
            limits=TEXT,
            tests=("test_text_normalize",),
            tags={"text"},
        ),
        make(
            plugin_id="text.regex.match",
            name="Match a regular expression",
            description="search / fullmatch / findall with a guarded pattern (no "
            "backreferences, no nested quantifiers, per-item length budget).",
            category=X,
            capabilities={"text.match.regex"},
            input_model=TextInput,
            config_model=RegexConfig,
            output_model=RegexOutput,
            handler=regex_match,
            limits=TEXT,
            tests=("test_regex_match", "test_regex_refusals"),
            tags={"text"},
        ),
        make(
            plugin_id="text.extract.fields",
            name="Extract named fields",
            description="Extract fields with a guarded regex's named groups; first or all "
            "matches; adds one column per field to a table.",
            category=X,
            capabilities={"text.extract.fields"},
            input_model=TextInput,
            config_model=ExtractConfig,
            output_model=ExtractOutput,
            handler=extract_fields,
            limits=TEXT,
            tests=("test_extract_fields",),
            tags={"text"},
            replaces_ai_purpose="unstructured_interpretation",
        ),
        make(
            plugin_id="text.extract.urls",
            name="Extract URLs",
            description="Find http(s)/ftp URLs, trim trailing punctuation and validate them "
            "with urllib.parse (host, port, scheme, optional domain allow-list). URLs with "
            "embedded credentials are dropped. Nothing is fetched.",
            category=X,
            capabilities={"text.extract.urls"},
            input_model=TextInput,
            config_model=UrlConfig,
            output_model=UrlOutput,
            handler=extract_urls,
            limits=TEXT,
            tests=("test_extract_urls",),
            tags={"text"},
        ),
        make(
            plugin_id="text.keywords.match",
            name="Match keywords",
            description="Count occurrences of up to 500 keywords (NFKC, optional case and "
            "whole-word matching; longest keyword wins on overlap).",
            category=X,
            capabilities={"text.match.keywords"},
            input_model=TextInput,
            config_model=KeywordConfig,
            output_model=KeywordOutput,
            handler=match_keywords,
            limits=TEXT,
            tests=("test_keywords",),
            tags={"text"},
        ),
        make(
            plugin_id="text.duplicates",
            name="Detect duplicate text",
            description="Exact duplicates (normalised hash) and near duplicates (word-shingle "
            "Jaccard >= threshold, up to 5,000 items).",
            category=X,
            capabilities={"text.detect.duplicates"},
            input_model=TextInput,
            config_model=DuplicatesConfig,
            output_model=DuplicatesOutput,
            handler=find_duplicates,
            limits=TEXT,
            tests=("test_text_duplicates",),
            tags={"text", "quality"},
        ),
    ]
