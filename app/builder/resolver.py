"""Deterministic requirement resolution (Phase 4, Workstream A).

Turns a requirement (text + structured parameters) into a `Resolution`: which existing workflow
answers it, which plugins cover its capability needs, which capabilities are missing, which
parameters are known, and whether AI would be needed. It NEVER calls a model: nothing here
imports app.ai.gateway or a provider, and every step is a lookup over fixed data
(app/builder/vocabulary.py) and database rows.

It does not understand arbitrary language. The text is normalised and matched against the
vocabulary; every explanation names the vocabulary entries that matched, and words outside the
vocabulary are listed as `unmatched_terms` (informative only).

Resolution order:

1. `builder.requirement_mappings` by `requirement_key` -> published workflow versions
   (`via="mapping"`, score 1.0). A mapping wins over every pattern. Mappings are the
   user's own: one counts only for the owner of the proposal it was published from.
2. `KNOWN_PATTERNS` over the normalised text -> the pattern's workflows that exist in
   `orch.workflow_versions` (latest usable version: a v2 version needs its compiled plan). A
   pattern's workflow is proposed only when its pinned plugins (plus the pattern's `covers`)
   cover every capability need of the text; otherwise the explanation says what it lacks.
3. Catalogue workflows (`orch.workflows`) by title/description word overlap, as low-score
   `via="catalogue"` suggestions. They never decide the outcome.
4. Capability needs from the lexicon, each resolved with `app.plugins.discovery` over the
   executable lifecycles (active, deprecated).
5. Gaps: needs with no executable plugin, and `KNOWN_GAPS` phrases. A need or known gap whose
   capability a registered but non-executable plugin already declares (e.g. a generated
   draft) is a gap with `generation_allowed=False`: generating it again would duplicate it. A
   known gap whose capability an executable plugin now provides becomes an ordinary need.
6. Parameters: structured `params` win; otherwise values are extracted from the text
   deterministically (quoted values, k=v pairs, file names, currency codes, interval words,
   "top N", thresholds with units, boolean flags), each with its source span.
7. Ambiguity: two pattern workflows with the same top score from different patterns, or a
   parameter with conflicting values in the text.
8. Outcome and `AiDecision`.

Requirement key (`requirement_key`): sha256 of the canonical JSON

    {"key_version": "1",
     "text": normalize(<text with every parameter VALUE replaced by a typed placeholder>),
     "params": {<structured parameter name>: <JSON type of its value>}}

Placeholders: `_str_` (quoted value), `_val_` (the value of k=v; the key name stays),
`_file_<ext>_` (file name; the extension stays, a CSV is not an Excel workbook), `_cur_`
(currency code), `_interval_` (hourly/daily/weekly or 4h-style intervals), `_num_` (any other
number). Structured parameters contribute their NAMES and JSON types only. So variations of
one requirement that differ only in values ("top 5 in a.csv to EUR" / "top 10 in b.csv to GBP",
or different CSV contents) share one key, and a mapping made for one is reused by all of them
(for the same user).
Words that change meaning (capability words, flags such as "non-stop") stay in the key.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.builder import vocabulary as V
from app.builder.contracts import (
    AiBlock,
    AiDecision,
    AiMode,
    AiReason,
    Ambiguity,
    CapabilityGap,
    CapabilityNeed,
    Outcome,
    ParamNeed,
    ParamValue,
    PluginMatch,
    Resolution,
    WorkflowMatch,
)
from app.models.builder import BuilderRequirementMapping, BuilderWorkflowProposal
from app.models.orch import OrchWorkflow, OrchWorkflowVersion
from app.models.plugins import PluginVersion
from app.plugins import discovery
from app.plugins.contract import Lifecycle

KEY_VERSION = "1"
MAX_PLUGINS_PER_NEED = 5
MAX_CATALOGUE_MATCHES = 5
CATALOGUE_MAX_SCORE = 0.5
CATALOGUE_MIN_OVERLAP = 2
ALL_LIFECYCLES = frozenset(s.value for s in Lifecycle)

# --------------------------------------------------------------------------- normalisation

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_INNER = re.compile(r"(?<=\w)([.=])(?=\w)")  # "products.csv", "3.5", "top_n=5"
_PCT = re.compile(r"(?<=\d)%")
_DROP = re.compile(r"[^\w\s\x01\x02\x03]")
_PROTECT = {".": "\x01", "=": "\x02"}
_RESTORE = str.maketrans({"\x01": ".", "\x02": "=", "\x03": "%"})


def normalize(text: str) -> str:
    """Casefold (after NFKC), keep word characters plus the `.` and `=` inside a token and
    `%` after a digit; every other character is a space; whitespace is collapsed.
    Deterministic and idempotent."""
    t = unicodedata.normalize("NFKC", text or "").casefold()
    t = _CTRL.sub(" ", t)
    t = _INNER.sub(lambda m: _PROTECT[m.group(1)], t)
    t = _PCT.sub("\x03", t)
    t = _DROP.sub(" ", t)
    return " ".join(t.translate(_RESTORE).split())


# --------------------------------------------------------------------------- parameters

_CODES = "|".join(sorted(V.CURRENCY_CODES))
_EXT = "csv|tsv|xlsx|xls|json|pdf|txt"
_RE_QUOTED = re.compile(r"\"([^\"\n]{1,200})\"|“([^”\n]{1,200})”|(?<!\w)'([^'\n]{1,200})'(?!\w)")
_RE_KV = re.compile(r"(?<![\w.])([A-Za-z][A-Za-z0-9_]{0,39})\s*=\s*([^\s,;]+)")
_RE_FILE = re.compile(rf"(?<![\w.\-])([\w\-][\w.\-]{{0,99}})\.({_EXT})\b", re.IGNORECASE)
_RE_TOP = re.compile(r"\btop\s+(\d{1,4})\b", re.IGNORECASE)
_RE_PERCENT = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:%|percent\b)", re.IGNORECASE)
_RE_DURATION = re.compile(
    r"\b(?:under|within|less than|at most|max(?:imum)?|up to)\s+(\d+(?:\.\d+)?)\s*"
    r"(hours?|hrs?|h|minutes?|mins?|m)\b",
    re.IGNORECASE,
)
# A price cap needs a price word or a currency symbol ("budget of 500", "under $500");
# "below 30" alone is only an upper bound (`max_value`).
_RE_PRICE = re.compile(
    r"\b(?:(?:budget|price|prices|cost|fare|fares)(?:\s+(?:of|under|below|up to|at most))?"
    r"|cheaper than)\s+[$€£]?(\d+(?:\.\d+)?)\b"
    r"|\b(?:under|below|less than|at most|up to|max(?:imum)?)\s+[$€£](\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_RE_MAX = re.compile(
    r"\b(?:under|below|less than|at most|up to|max(?:imum)?)\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE
)
_RE_INTERVAL_N = re.compile(
    r"(?<![\w.])(\d{1,3}\s?[mhdw])\b(?=\s+(?:candles?|bars?|interval|timeframe))", re.IGNORECASE
)
_RE_INTERVAL_W = re.compile(
    r"\b(?:(to|into|as)\s+)?(" + "|".join(V.INTERVAL_WORDS) + r")\b", re.IGNORECASE
)
_RE_CURRENCY = re.compile(rf"\b({_CODES})\b", re.IGNORECASE)
_RE_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_RE_WORD_BEFORE = re.compile(r"(\w+)\W*$")


@dataclass(frozen=True, slots=True)
class Found:
    """A parameter value found in the text (or a value that only needs a key placeholder:
    name None)."""

    name: str | None
    value: Any
    span: tuple[int, int]  # where the value is
    cut: tuple[int, int]  # what the key placeholder replaces
    placeholder: str


@dataclass
class Extraction:
    found: list[Found] = field(default_factory=list)
    params: list[ParamValue] = field(default_factory=list)
    ambiguities: list[Ambiguity] = field(default_factory=list)


def _coerce(raw: str) -> Any:
    low = raw.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if re.fullmatch(r"-?\d{1,15}", raw):
        return int(raw)
    if re.fullmatch(r"-?\d{1,15}\.\d{1,15}", raw):
        return float(raw)
    return raw.strip("\"'")


def _number(raw: str) -> int | float:
    return int(raw) if raw.isdigit() else float(raw)


def _flag_regex(phrase: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in phrase.split()]
    return re.compile(r"\b" + r"[\s\-/]*".join(words) + r"\b", re.IGNORECASE)


_FLAG_RES = tuple((_flag_regex(p), name, value) for p, (name, value) in V.FLAG_PHRASES.items())


def _scan(text: str) -> list[Found]:
    """Every value in the text, earliest rule first; a character belongs to one value."""
    taken: list[tuple[int, int]] = []
    out: list[Found] = []
    counts: dict[str, int] = {}

    def free(a: int, b: int) -> bool:
        return all(b <= s or a >= e for s, e in taken)

    def add(
        name: str | None,
        value: Any,
        span: tuple[int, int],
        cut: tuple[int, int],
        ph: str,
        *,
        numbered: bool = False,
    ) -> None:
        if not free(*cut):
            return
        taken.append(cut)
        if name is not None and numbered:
            counts[name] = counts.get(name, 0) + 1
            if counts[name] > 1:
                name = f"{name}_{counts[name]}"
        out.append(Found(name, value, span, cut, ph))

    for m in _RE_QUOTED.finditer(text):
        g = next(i for i in (1, 2, 3) if m.group(i) is not None)
        before = _RE_WORD_BEFORE.search(text[: m.start()])
        word = before.group(1).casefold() if before else ""
        name = word if word in V.QUOTE_NAMES else "quoted"
        add(name, m.group(g), m.span(g), m.span(), " _str_ ", numbered=True)
    for m in _RE_KV.finditer(text):
        add(m.group(1).casefold(), _coerce(m.group(2)), m.span(2), m.span(2), "_val_")
    for m in _RE_FILE.finditer(text):
        ext = m.group(2).casefold()
        ph = f" _file_{V.FILE_EXTENSIONS.get(ext, ext)}_ "
        add("file", m.group(0), m.span(), m.span(), ph, numbered=True)
    for m in _RE_TOP.finditer(text):
        add("top_n", int(m.group(1)), m.span(1), m.span(1), "_num_")
    for m in _RE_PERCENT.finditer(text):
        add("percent", _number(m.group(1)), m.span(1), m.span(1), "_num_")
    for m in _RE_DURATION.finditer(text):
        n = _number(m.group(1))
        minutes = n * 60 if m.group(2).casefold().startswith("h") else n
        add("max_duration_minutes", minutes, m.span(1), m.span(1), "_num_")
    for m in _RE_PRICE.finditer(text):
        g = 1 if m.group(1) is not None else 2
        add("max_price", _number(m.group(g)), m.span(g), m.span(g), "_num_")
    for m in _RE_MAX.finditer(text):
        add("max_value", _number(m.group(1)), m.span(1), m.span(1), "_num_")
    for m in _RE_INTERVAL_N.finditer(text):
        add("interval", m.group(1).replace(" ", "").casefold(), m.span(1), m.span(1), "_interval_")
    for m in _RE_INTERVAL_W.finditer(text):
        target = m.group(1) is not None
        word = m.group(2).casefold()
        # Plain interval words are settled in _settle_intervals (one word: the interval).
        add(
            "interval" if target else "~interval",
            V.INTERVAL_WORDS[word],
            m.span(2),
            m.span(2),
            "_interval_",
        )
    for m in _RE_CURRENCY.finditer(text):
        before = _RE_WORD_BEFORE.search(text[: m.start()])
        prev = before.group(1).casefold() if before else ""
        code = m.group(1).upper()
        if prev in V.CURRENCY_TARGET_WORDS:
            name = "target_currency"
        elif prev in V.CURRENCY_SOURCE_WORDS:
            name = "source_currency"
        else:
            name = "~currency"
        add(name, code, m.span(1), m.span(1), "_cur_")
    for m in _RE_NUMBER.finditer(text):
        add(None, None, m.span(), m.span(), "_num_")
    return out


def _template(text: str, found: Iterable[Found]) -> str:
    parts: list[str] = []
    pos = 0
    for f in sorted(found, key=lambda f: f.cut):
        a, b = f.cut
        parts.append(text[pos:a])
        parts.append(f.placeholder)
        pos = b
    parts.append(text[pos:])
    return "".join(parts)


def extract_params(text: str, params: Mapping[str, Any] | None = None) -> Extraction:
    """Parameters of a requirement: structured `params` first (they win), then values found
    in the text. Conflicting text values of one name are an Ambiguity (the first is kept)."""
    params = params or {}
    found = _scan(text)
    ex = Extraction(found=found)
    for name in sorted(params):
        ex.params.append(ParamValue(name=str(name), value=params[name], source="structured"))
    structured = {str(k) for k in params}

    by_name: dict[str, list[Found]] = {}
    for f in found:
        if f.name is not None:
            by_name.setdefault(f.name, []).append(f)
    # Plain interval words: one distinct word is the interval; several, without a "to daily"
    # target, are a conflict.
    plain = by_name.pop("~interval", [])
    if plain and "interval" not in by_name:
        by_name["interval"] = plain
    currencies = by_name.pop("~currency", [])
    for rx, name, value in _FLAG_RES:
        m = rx.search(text)
        if m is not None:
            by_name.setdefault(name, []).append(Found(name, value, m.span(), m.span(), ""))

    for name in sorted(by_name, key=lambda n: by_name[n][0].span):
        if name in structured:
            continue
        items = by_name[name]
        first = items[0]
        distinct: list[Any] = []
        for it in items:
            if it.value not in distinct:
                distinct.append(it.value)
        ex.params.append(ParamValue(name=name, value=first.value, source="text", span=first.span))
        if len(distinct) > 1:
            ex.ambiguities.append(
                Ambiguity(
                    kind="parameter",
                    message=f"The text gives several values for {name}; which one applies?",
                    options=[json.dumps(v) if not isinstance(v, str) else v for v in distinct],
                )
            )
    if currencies and "currencies" not in structured:
        codes: list[str] = []
        for c in currencies:
            if c.value not in codes:
                codes.append(c.value)
        ex.params.append(
            ParamValue(name="currencies", value=codes, source="text", span=currencies[0].span)
        )
    return ex


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list | tuple):
        return "array"
    return "object"


def key_text(text: str) -> str:
    """The normalised text with every parameter value replaced by its typed placeholder."""
    return normalize(_template(text, _scan(text)))


def requirement_key(text: str, params: Mapping[str, Any] | None) -> str:
    """sha256 hex of the requirement with parameter VALUES removed (see the module docstring):
    variations that differ only in values share the key."""
    payload = {
        "key_version": KEY_VERSION,
        "text": key_text(text),
        "params": {str(k): _json_type(v) for k, v in sorted((params or {}).items())},
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- vocabulary pass

_FILE_TOKEN = re.compile(rf"^[\w\-][\w.\-]*\.({_EXT})$")


@dataclass(frozen=True, slots=True)
class _Entry:
    words: tuple[str, ...]
    kind: str  # need | gap | flag
    payload: Any


def _build_index() -> dict[str, list[_Entry]]:
    entries: list[_Entry] = []
    for term in V.LEXICON:
        entries.append(_Entry(tuple(term.phrase.split()), "need", term.tags))
    for gap in V.KNOWN_GAPS:
        for p in gap.phrases:
            entries.append(_Entry(tuple(p.split()), "gap", gap.gap))
    for p, flag in V.FLAG_PHRASES.items():
        entries.append(_Entry(tuple(p.split()), "flag", flag))
    index: dict[str, list[_Entry]] = {}
    for e in entries:
        index.setdefault(e.words[0], []).append(e)
    for lst in index.values():
        lst.sort(key=lambda e: -len(e.words))
    return index


_INDEX = _build_index()
_PATTERN_WORDS = frozenset(w for p in V.KNOWN_PATTERNS for g in p.all_of for w in g)


@dataclass
class TextAnalysis:
    tokens: list[str]
    needs: dict[str, list[str]]  # tag -> phrases, first-seen order
    gaps: dict[str, tuple[CapabilityGap, list[str]]]  # gap key -> (template, phrases)
    patterns: dict[str, list[str]]  # pattern id -> words that satisfied its groups
    matched: list[tuple[str, str]]  # (phrase, what it means) for explanations
    unmatched: list[str]


def _tokens(text: str) -> list[str]:
    """Normalised words; a file name is read as its format word ("shop-b.csv" -> "csv")."""
    text = _RE_FILE.sub(lambda m: " " + m.group(2) + " ", text)
    out: list[str] = []
    for tok in normalize(text).split():
        m = _FILE_TOKEN.match(tok)
        out.append(V.FILE_EXTENSIONS.get(m.group(1), m.group(1)) if m else tok)
    return out


def analyse(text: str) -> TextAnalysis:
    """Pure vocabulary pass over the normalised text (longest phrase first)."""
    tokens = _tokens(text)
    used = [False] * len(tokens)
    needs: dict[str, list[str]] = {}
    gaps: dict[str, tuple[CapabilityGap, list[str]]] = {}
    matched: list[tuple[str, str]] = []

    def need(tag: str, phrase: str) -> None:
        needs.setdefault(tag, [])
        if phrase not in needs[tag]:
            needs[tag].append(phrase)
            matched.append((phrase, tag))

    i = 0
    while i < len(tokens):
        hit: _Entry | None = None
        for e in _INDEX.get(tokens[i], ()):
            n = len(e.words)
            if tuple(tokens[i : i + n]) == e.words and not any(used[i : i + n]):
                hit = e
                break
        if hit is None:
            i += 1
            continue
        n = len(hit.words)
        phrase = " ".join(hit.words)
        for j in range(i, i + n):
            used[j] = True
        if hit.kind == "need":
            window = tokens[max(0, i - V.EXPORT_WINDOW) : i]
            export = V.EXPORT_FORMATS.get(tokens[i]) if n == 1 else None
            if export and any(w in V.EXPORT_VERBS for w in window):
                need(export, phrase)
            else:
                for tag in hit.payload:
                    need(tag, phrase)
        elif hit.kind == "gap":
            gap: CapabilityGap = hit.payload
            entry = gaps.setdefault(gap.key, (gap, []))
            if phrase not in entry[1]:
                entry[1].append(phrase)
                matched.append((phrase, f"gap {gap.capability}"))
        else:
            matched.append((phrase, f"flag {hit.payload[0]}"))
        i += n

    # "to EUR" / "into GBP": a currency conversion.
    for i, tok in enumerate(tokens):
        if tok in V.CURRENCY_CODES and i > 0 and tokens[i - 1] in V.CURRENCY_TARGET_WORDS:
            used[i] = used[i - 1] = True
            need(V.CURRENCY_CONVERSION_TAG, f"{tokens[i - 1]} {tok}")
    # A specific export format makes the generic "export" need redundant.
    if "report.export" in needs and any(t.startswith("report.export.") for t in needs):
        del needs["report.export"]

    present = set(tokens)
    patterns: dict[str, list[str]] = {}
    for p in V.KNOWN_PATTERNS:
        words: list[str] = []
        for group in p.all_of:
            hits = sorted(group & present)
            if not hits:
                break
            words.extend(hits)
        else:
            patterns[p.id] = words

    known = V.STOPWORDS | V.FILLER_WORDS | V.DOMAIN_WORDS | _PATTERN_WORDS | V.CURRENCY_CODES
    unmatched: list[str] = []
    for tok, u in zip(tokens, used, strict=True):
        if u or tok in known or tok in V.INTERVAL_WORDS or len(tok) < 2:
            continue
        if "=" in tok or tok.startswith("_") or re.fullmatch(r"[\d.%]+[a-z]?", tok):
            continue
        if tok not in unmatched:
            unmatched.append(tok)
    ordered = dict(
        sorted(needs.items(), key=lambda kv: (V.stage_of(kv[0]), list(needs).index(kv[0])))
    )
    return TextAnalysis(tokens, ordered, gaps, patterns, matched, unmatched)


def novel_composition(tags: Iterable[str]) -> bool:
    """True when the needs span two specialised domains (no deterministic recipe)."""
    domains = {V.domain_of(t) for t in tags} - {"generic"}
    return len(domains) > 1


def covered(tag: str, caps: Iterable[str]) -> bool:
    return any(tag == c or tag.startswith(c + ".") or c.startswith(tag + ".") for c in caps)


# --------------------------------------------------------------------------- decision (pure)


def decide(
    *,
    workflows: Sequence[WorkflowMatch],
    needs: Sequence[CapabilityNeed],
    gaps: Sequence[CapabilityGap],
    ambiguities: Sequence[Ambiguity],
    ai_mode: AiMode,
    ai_block: AiBlock | None,
) -> tuple[Outcome, AiDecision]:
    """The outcome and the AI decision, from the resolved pieces. Pure."""
    fits = [w for w in workflows if w.via != "catalogue"]
    top = max(fits, key=lambda w: w.score) if fits else None
    reasons: list[AiReason] = []
    if gaps:
        outcome = Outcome.capability_gap
        if any(g.generation_allowed for g in gaps):
            reasons.append(AiReason.missing_capability)
        if ambiguities:
            reasons.append(AiReason.ambiguous_requirement)
    elif ambiguities:
        outcome = Outcome.ambiguous
        reasons.append(AiReason.ambiguous_requirement)
    elif top is not None:
        outcome = Outcome.needs_parameters if top.missing_inputs else Outcome.reuse_workflow
    elif needs:
        if novel_composition(n.capability for n in needs):
            outcome = Outcome.needs_ai_design
            reasons.append(AiReason.novel_composition)
        else:
            outcome = Outcome.compose
    else:
        outcome = Outcome.needs_ai_design
        reasons.append(AiReason.no_known_pattern)

    needed = bool(reasons)
    blocked_by: AiBlock | None = None
    if needed:
        blocked_by = AiBlock.request_ai_off if ai_mode == AiMode.off else ai_block
    allowed = needed and blocked_by is None and ai_mode == AiMode.allowed

    if outcome == Outcome.reuse_workflow and top is not None:
        text = (
            f"Existing approved workflow {top.workflow_id} v{top.version} covers this; "
            "no AI needed."
        )
    elif outcome == Outcome.needs_parameters and top is not None:
        text = (
            f"Existing approved workflow {top.workflow_id} v{top.version} covers this once "
            f"you supply: {', '.join(top.missing_inputs)}. No AI needed."
        )
    elif outcome == Outcome.compose:
        text = (
            "Active plugins cover every recognised need; a workflow can be composed "
            "deterministically. No AI needed."
        )
    elif outcome == Outcome.capability_gap and not needed:
        text = (
            "A requested capability is refused by policy and will not be generated; "
            "no AI is needed or used."
        )
    else:
        why = {
            AiReason.no_known_pattern: "nothing in the vocabulary matched the requirement",
            AiReason.ambiguous_requirement: "the requirement can be read in several ways "
            "(you can also resolve this yourself by choosing an option)",
            AiReason.novel_composition: "the needs span domains that no deterministic "
            "recipe connects",
            AiReason.missing_capability: "a capability has no plugin and would have to be "
            "generated",
        }
        text = "AI would be needed because " + "; ".join(why[r] for r in reasons) + "."
        if blocked_by == AiBlock.request_ai_off:
            text += " AI is off for this request, so nothing will be sent to a model."
        elif blocked_by is not None:
            text += f" AI is unavailable ({blocked_by.value}), so nothing will be sent."
        elif allowed:
            text += " AI is allowed for this request."
    return outcome, AiDecision(
        needed=needed, reasons=reasons, allowed=allowed, blocked_by=blocked_by, explanation=text
    )


# --------------------------------------------------------------------------- database helpers


@dataclass(frozen=True, slots=True)
class _Facts:
    execution_mode: str
    ai_usage: str
    permissions: tuple[str, ...]
    lifecycle: str


async def _version_facts(db: AsyncSession) -> dict[str, _Facts]:
    rows = (
        await db.execute(
            select(
                PluginVersion.plugin_id,
                PluginVersion.version,
                PluginVersion.execution_mode,
                PluginVersion.ai_usage,
                PluginVersion.permissions,
                PluginVersion.lifecycle,
            )
        )
    ).all()
    return {
        f"{p}@{v}": _Facts(m, a, tuple(sorted(perm or [])), lc) for p, v, m, a, perm, lc in rows
    }


def _usable(row: OrchWorkflowVersion) -> bool:
    return row.schema_version != 2 or row.plan is not None


async def _latest_usable(
    db: AsyncSession, ids: Sequence[str]
) -> dict[str, tuple[OrchWorkflowVersion, OrchWorkflow]]:
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(OrchWorkflowVersion, OrchWorkflow)
            .join(OrchWorkflow, OrchWorkflow.id == OrchWorkflowVersion.workflow_id)
            .where(OrchWorkflowVersion.workflow_id.in_(list(ids)))
            .order_by(OrchWorkflowVersion.workflow_id, OrchWorkflowVersion.version.desc())
        )
    ).all()
    out: dict[str, tuple[OrchWorkflowVersion, OrchWorkflow]] = {}
    for ver, wf in rows:
        if ver.workflow_id not in out and _usable(ver):
            out[ver.workflow_id] = (ver, wf)
    return out


async def _mapped(
    db: AsyncSession, key: str, user_id: uuid.UUID | None
) -> list[tuple[OrchWorkflowVersion, OrchWorkflow]]:
    """The user's own mappings only: a mapping counts for the owner of the proposal it was
    published from (another user's approved requirement is not their default answer, and a
    mapping whose proposal is gone counts for nobody)."""
    if user_id is None:
        return []
    rows = (
        await db.execute(
            select(OrchWorkflowVersion, OrchWorkflow)
            .join(
                BuilderRequirementMapping,
                (BuilderRequirementMapping.workflow_id == OrchWorkflowVersion.workflow_id)
                & (BuilderRequirementMapping.workflow_version == OrchWorkflowVersion.version),
            )
            .join(OrchWorkflow, OrchWorkflow.id == OrchWorkflowVersion.workflow_id)
            .join(
                BuilderWorkflowProposal,
                BuilderWorkflowProposal.id == BuilderRequirementMapping.source_proposal_id,
            )
            .where(BuilderRequirementMapping.requirement_key == key)
            .where(BuilderWorkflowProposal.owner_user_id == user_id)
            .order_by(BuilderRequirementMapping.id.desc())
        )
    ).all()
    seen: set[tuple[str, int]] = set()
    out: list[tuple[OrchWorkflowVersion, OrchWorkflow]] = []
    for ver, wf in rows:
        if (ver.workflow_id, ver.version) not in seen and _usable(ver):
            seen.add((ver.workflow_id, ver.version))
            out.append((ver, wf))
    return out


def _pattern_for(workflow_id: str) -> V.KnownPattern | None:
    return next((p for p in V.KNOWN_PATTERNS if workflow_id in p.workflow_ids), None)


def _type_ok(value: Any, json_type: str) -> bool:
    actual = _json_type(value)
    if json_type == "number":
        return actual in ("number", "integer")
    return actual == json_type


def _pins(definition: Mapping[str, Any]) -> list[str]:
    return [str(s.get("plugin")) for s in definition.get("steps") or [] if isinstance(s, dict)]


def _workflow_match(
    ver: OrchWorkflowVersion,
    wf: OrchWorkflow,
    *,
    via: Literal["mapping", "pattern", "catalogue"],
    score: float,
    pattern: V.KnownPattern | None,
    values: Mapping[str, Any],
    facts: Mapping[str, _Facts],
) -> WorkflowMatch:
    definition = ver.definition or {}
    pins = _pins(definition)
    targets: dict[str, tuple[str, str] | None] = {}
    inputs: list[ParamNeed] = []
    if ver.schema_version == 2:
        for name, spec in sorted((definition.get("inputs") or {}).items()):
            spec = spec if isinstance(spec, dict) else {}
            inputs.append(
                ParamNeed(
                    name=name,
                    type=str(spec.get("type") or "string"),
                    required=spec.get("default") is None,
                    description=str(spec.get("description") or ""),
                )
            )
            targets[name] = None
        python_only = bool(definition.get("python_only", True))
    else:
        v1: Mapping[str, tuple[str, str]] = (
            pattern.v1_inputs.get(wf.id) if pattern else None
        ) or {}
        for name, (step, field_name) in sorted(v1.items()):
            inputs.append(
                ParamNeed(
                    name=name,
                    type="string",
                    required=True,
                    description=f"content passed to step {step} ({field_name})",
                )
            )
            targets[name] = (step, field_name)
        python_only = all(facts.get(p) is not None and facts[p].ai_usage == "none" for p in pins)

    aliases = pattern.input_aliases if pattern else {}
    run_inputs: dict[str, Any] = {}
    missing: list[str] = []
    for need in inputs:
        value: Any = None
        found = False
        for cand in (need.name, *aliases.get(need.name, ())):
            if cand in values and _type_ok(values[cand], need.type):
                value, found = values[cand], True
                break
        if not found:
            if need.required:
                missing.append(need.name)
            continue
        target = targets[need.name]
        if target is None:
            run_inputs[need.name] = value
        else:
            run_inputs.setdefault(target[0], {})[target[1]] = value
    return WorkflowMatch(
        workflow_id=wf.id,
        version=ver.version,
        title=wf.title,
        score=score,
        via=via,
        pattern_id=pattern.id if pattern and via == "pattern" else None,
        inputs=inputs,
        missing_inputs=missing,
        run_inputs=run_inputs,
        python_only=python_only,
        plugins=pins,
    )


def _plugin_match(m: discovery.Match, tag: str, facts: Mapping[str, _Facts]) -> PluginMatch:
    c = m.candidate
    ref = f"{c.plugin_id}@{c.version}"
    f = facts.get(ref)
    matched = [t for t in c.capabilities if t == tag or t.startswith(tag + ".")]
    return PluginMatch(
        ref=ref,
        plugin_id=c.plugin_id,
        version=c.version,
        name=c.name,
        capabilities=list(c.capabilities),
        matched=matched,
        exact=m.exact_capability,
        score=1.0 if m.exact_capability else 0.8,
        lifecycle=c.lifecycle,
        execution_mode=f.execution_mode if f else "unknown",
        side_effect=c.side_effect,
        permissions=list(c.permissions),
        ai_usage=f.ai_usage if f else "unknown",
    )


def _gap_for_need(tag: str, terms: list[str], blocked: Sequence[discovery.Match]) -> CapabilityGap:
    key = re.sub(r"[^a-z0-9_]", "_", tag.casefold())[:40]
    if not key or not key[0].isalpha():
        key = ("g_" + key)[:40]
    if blocked:
        refs = ", ".join(
            f"{b.candidate.plugin_id}@{b.candidate.version} ({b.candidate.lifecycle})"
            for b in blocked
        )
        return CapabilityGap(
            key=key,
            capability=tag,
            title=f"{tag} (registered, not executable)",
            description=f"Registered plugins declare {tag} but none is active: {refs}.",
            terms=terms,
            reason=f"No active plugin provides {tag}; registered but not executable: {refs}.",
            generation_allowed=False,
            refusal=f"Not generated: {refs} already declares this capability; it needs "
            "validation and approval, not a duplicate.",
        )
    return CapabilityGap(
        key=key,
        capability=tag,
        title=tag,
        description=f"A plugin providing {tag}.",
        terms=terms,
        reason=f"No registered plugin provides {tag}.",
    )


def _catalogue_score(req: set[str], wf: OrchWorkflow) -> float:
    words = set(normalize(f"{wf.title} {wf.description}").split()) - V.STOPWORDS
    overlap = req & words
    if len(overlap) < CATALOGUE_MIN_OVERLAP or not req:
        return 0.0
    return round(min(CATALOGUE_MAX_SCORE, CATALOGUE_MAX_SCORE * len(overlap) / len(req)), 3)


# --------------------------------------------------------------------------- resolve


async def resolve(
    db: AsyncSession,
    *,
    text: str,
    params: dict[str, Any],
    ai_mode: AiMode,
    user_id: uuid.UUID | None,
    ai_block: AiBlock | None,
    settings: Any = None,
) -> Resolution:
    """Deterministic resolution of one requirement. Reads only; never calls a model.
    `user_id` scopes plugin reuse counts (discovery); `settings` (BuilderSettings) bounds the
    number of text-extracted parameters."""
    params = dict(params or {})
    key = requirement_key(text, params)
    an = analyse(text)
    ex = extract_params(text, params)
    max_params = int(getattr(settings, "BUILDER_MAX_PARAMS", 64) or 64)
    text_params = [p for p in ex.params if p.source == "text"][:max_params]
    param_values = [p for p in ex.params if p.source == "structured"] + text_params
    values = {p.name: p.value for p in param_values}
    explanation: list[str] = []

    if an.matched:
        explanation.append(
            "Vocabulary matched: " + "; ".join(f"'{p}' -> {m}" for p, m in an.matched) + "."
        )
    else:
        explanation.append("No vocabulary entry matched the requirement text.")

    facts = await _version_facts(db)
    candidates = await discovery.load_candidates(db, user_id=user_id)
    caps_by_ref = {f"{c.plugin_id}@{c.version}": c.capabilities for c in candidates}

    # 4-5. needs and gaps
    needs: list[CapabilityNeed] = []
    gaps: list[CapabilityGap] = []
    for tag, terms in an.needs.items():
        ms = discovery.rank(candidates, discovery.Query(capability=tag))
        if ms:
            needs.append(
                CapabilityNeed(
                    capability=tag,
                    terms=terms,
                    status="available",
                    plugins=[_plugin_match(m, tag, facts) for m in ms[:MAX_PLUGINS_PER_NEED]],
                )
            )
            continue
        blocked = discovery.rank(
            candidates, discovery.Query(capability=tag, lifecycles=ALL_LIFECYCLES)
        )
        gap = _gap_for_need(tag, terms, blocked)
        needs.append(
            CapabilityNeed(
                capability=tag,
                terms=terms,
                status="blocked" if blocked else "missing",
                note=gap.reason,
            )
        )
        gaps.append(gap)
    for gap_template, terms in an.gaps.values():
        tag = gap_template.capability
        if gap_template.generation_allowed:
            ms = discovery.rank(candidates, discovery.Query(capability=tag))
            if ms:  # a plugin now provides it: an ordinary need, no gap
                needs.append(
                    CapabilityNeed(
                        capability=tag,
                        terms=terms,
                        status="available",
                        plugins=[_plugin_match(m, tag, facts) for m in ms[:MAX_PLUGINS_PER_NEED]],
                    )
                )
                explanation.append(f"{tag} was a known gap; {ms[0].candidate.plugin_id} covers it.")
                continue
            blocked = discovery.rank(
                candidates, discovery.Query(capability=tag, lifecycles=ALL_LIFECYCLES)
            )
            if blocked:
                dup = _gap_for_need(tag, terms, blocked)
                gaps.append(
                    gap_template.model_copy(
                        update={
                            "terms": terms,
                            "generation_allowed": False,
                            "refusal": dup.refusal,
                            "reason": dup.reason,
                        }
                    )
                )
                continue
        gaps.append(gap_template.model_copy(update={"terms": terms}))
    for g in gaps:
        if g.generation_allowed:
            explanation.append(
                f"Missing capability {g.capability} ({', '.join(g.terms)}): {g.reason}"
            )
        else:
            explanation.append(
                f"Refused capability {g.capability} ({', '.join(g.terms)}): {g.refusal}"
            )

    need_tags = [n.capability for n in needs]

    # 1. mappings
    workflows: list[WorkflowMatch] = []
    mapped = await _mapped(db, key, user_id)
    for ver, wf in mapped:
        workflows.append(
            _workflow_match(
                ver,
                wf,
                via="mapping",
                score=1.0,
                pattern=_pattern_for(wf.id),
                values=values,
                facts=facts,
            )
        )
    if mapped:
        explanation.append(
            "Requirement mapping hit: "
            + ", ".join(f"{v.workflow_id} v{v.version}" for v, _ in mapped)
            + " (approved for this requirement key)."
        )

    # 2. known patterns
    seen = {(w.workflow_id, w.version) for w in workflows}
    pattern_ids = [p for p in V.KNOWN_PATTERNS if p.id in an.patterns]
    latest = await _latest_usable(db, [w for p in pattern_ids for w in p.workflow_ids])
    pattern_matches: list[WorkflowMatch] = []
    for p in pattern_ids:
        explanation.append(f"Known pattern '{p.id}' matched on: {', '.join(an.patterns[p.id])}.")
        for rank_i, wid in enumerate(p.workflow_ids):
            if wid not in latest:
                explanation.append(f"Pattern workflow {wid} is not published here; skipped.")
                continue
            ver, wf = latest[wid]
            caps = {c for pin in _pins(ver.definition or {}) for c in caps_by_ref.get(pin, ())}
            lacking = [t for t in need_tags if not covered(t, caps | set(p.covers))]
            if lacking:
                explanation.append(
                    f"{wid} v{ver.version} does not cover: {', '.join(lacking)}; not proposed."
                )
                continue
            if (wid, ver.version) in seen:
                continue
            seen.add((wid, ver.version))
            pattern_matches.append(
                _workflow_match(
                    ver,
                    wf,
                    via="pattern",
                    score=round(p.score - 0.05 * rank_i, 3),
                    pattern=p,
                    values=values,
                    facts=facts,
                )
            )
    workflows.extend(pattern_matches)

    # 3. catalogue suggestions
    req_words = {
        t for t in an.tokens if t not in V.STOPWORDS and t not in V.FILLER_WORDS and len(t) > 2
    }
    wf_rows = (
        await db.execute(select(OrchWorkflow).order_by(OrchWorkflow.id).limit(500))
    ).scalars()
    scored = sorted(
        (
            (s, wf)
            for wf in wf_rows
            if wf.id not in {w.workflow_id for w in workflows}
            and (s := _catalogue_score(req_words, wf)) > 0
        ),
        key=lambda x: (-x[0], x[1].id),
    )[:MAX_CATALOGUE_MATCHES]
    cat_latest = await _latest_usable(db, [wf.id for _, wf in scored])
    for s, wf in scored:
        if wf.id in cat_latest:
            ver, _ = cat_latest[wf.id]
            workflows.append(
                _workflow_match(
                    ver,
                    wf,
                    via="catalogue",
                    score=s,
                    pattern=_pattern_for(wf.id),
                    values=values,
                    facts=facts,
                )
            )

    # 7. ambiguity
    ambiguities = list(ex.ambiguities)
    if not mapped and pattern_matches:
        best: dict[str, WorkflowMatch] = {}
        for w in pattern_matches:
            pid = w.pattern_id or ""
            if pid not in best or w.score > best[pid].score:
                best[pid] = w
        tops = sorted(best.values(), key=lambda w: -w.score)
        if len(tops) > 1 and tops[0].score == tops[1].score:
            tied = [w for w in tops if w.score == tops[0].score]
            ambiguities.append(
                Ambiguity(
                    kind="workflow",
                    message="Several known patterns fit equally well; which workflow is meant?",
                    options=[f"{w.workflow_id}@{w.version}" for w in tied],
                )
            )

    order = {"mapping": 0, "pattern": 1, "catalogue": 2}
    workflows.sort(key=lambda w: (order[w.via], -w.score, w.workflow_id))

    # 8. outcome
    outcome, ai = decide(
        workflows=workflows,
        needs=needs,
        gaps=gaps,
        ambiguities=ambiguities,
        ai_mode=ai_mode,
        ai_block=ai_block,
    )
    top = next((w for w in workflows if w.via != "catalogue"), None)
    missing_params: list[ParamNeed] = []
    if top is not None:
        missing_params = [n for n in top.inputs if n.name in top.missing_inputs]
    if top is not None and outcome in (
        Outcome.reuse_workflow,
        Outcome.needs_parameters,
        Outcome.ambiguous,
    ):
        chosen = top.plugins
    else:
        chosen = [n.plugins[0].ref for n in needs if n.plugins]
    permissions = sorted(
        {p for ref in chosen for p in (facts[ref].permissions if ref in facts else ())}
    )

    if an.unmatched:
        explanation.append(
            "Words outside the vocabulary (not interpreted): " + ", ".join(an.unmatched) + "."
        )
    explanation.append(ai.explanation)
    return Resolution(
        requirement_key=key,
        outcome=outcome,
        workflows=workflows,
        needs=needs,
        gaps=gaps,
        params=param_values,
        missing_params=missing_params,
        ambiguities=ambiguities,
        permissions=permissions,
        unmatched_terms=an.unmatched,
        ai=ai,
        explanation=explanation,
    )


__all__ = [
    "KEY_VERSION",
    "Extraction",
    "TextAnalysis",
    "analyse",
    "covered",
    "decide",
    "extract_params",
    "key_text",
    "normalize",
    "novel_composition",
    "requirement_key",
    "resolve",
]
