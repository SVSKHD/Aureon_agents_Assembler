"""Phase 3 versions of the regex plugins on the bounded engine (P2-D3).

`text.regex.match`, `text.extract.fields`, `data.table.filter` (`matches`) and
`data.table.validate` (`regex` rules) get version 1.1.0: same input, config and output
schemas, same behaviour for everything except the pattern engine, which is RE2
(app/plugins/library/regex_engine.py: linear-time matching, RE2 syntax, ASCII `\\d \\w \\s
\\b`, no backreferences or lookaround).

Version 1.0.0 stays in the catalogue unchanged (handler source, checksum and behaviour):
published versions are immutable, and immutable workflow versions in production pin
`data.table.filter@1.0.0` (app/plugins/demos.py), so removing the 1.0.0 code path would
break them. New workflows should pin 1.1.0; 1.0.0 can be deprecated once nothing pins it.

The 1.1.0 handlers reuse the 1.0.0 modules' private helpers (same item extraction, table
shaping and predicate walk) so the only difference is the engine. They live in this module
so the 1.0.0 modules stay byte-identical.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.plugins.contract import PluginContext, PluginSpec, Provenance
from app.plugins.library import ingestion, text, transform
from app.plugins.library.common import new_table, require_columns
from app.plugins.library.regex_engine import BoundedPattern, bounded_regex
from app.plugins.library.types import MAX_NAME_CHARS, DType, Issue, Scalar, Table, TableInput

VERSION = "1.1.0"
TEST_FILE = "tests/test_policy_regex_bounded.py"
ENGINE_NOTE = (
    " Bounded engine (RE2): linear-time matching, RE2 syntax (no backreferences or "
    "lookaround; \\d \\w \\s \\b are ASCII)."
)


def regex_match_bounded(
    ctx: PluginContext, inp: text.TextInput, cfg: text.RegexConfig
) -> text.RegexOutput:
    pat = bounded_regex(cfg.pattern, cfg.flags)
    results = []
    for s in text._items(inp, cfg.column):
        if s is None:
            results.append(text.RegexResult(matched=False, matches=[]))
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
        results.append(text.RegexResult(matched=bool(found), matches=found))
    matched = [r.matched for r in results]
    return text.RegexOutput(
        results=results,
        matched_count=sum(matched),
        table=text._table_with(inp, {cfg.target: ("boolean", list(matched))}),
    )


def extract_fields_bounded(
    ctx: PluginContext, inp: text.TextInput, cfg: text.ExtractConfig
) -> text.ExtractOutput:
    pat = bounded_regex(cfg.pattern, cfg.flags, need_groups=True)
    index: dict[str, int] = dict(pat.compiled.groupindex)
    names = sorted(index, key=lambda n: index[n])
    results: list[list[dict[str, str | None]]] = []
    for s in text._items(inp, cfg.column):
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
    return text.ExtractOutput(
        results=results,
        fields=names,
        matched_count=sum(1 for r in results if r),
        table=text._table_with(inp, new),
    )


def filter_rows_bounded(
    ctx: PluginContext, inp: TableInput, cfg: transform.FilterConfig
) -> transform.FilterOutput:
    t = inp.table
    conds: list[transform.Condition] = []
    transform._walk_pred(cfg.where, 0, conds)
    require_columns(t, [c.column for c in conds])
    regex: dict[int, Any] = {
        id(c): bounded_regex(str(c.value), () if c.case_sensitive else ("ignorecase",))
        for c in conds
        if c.op == "matches"
    }
    kept = [dict(r) for r in t.rows if transform._eval(cfg.where, r, regex)]
    return transform.FilterOutput(
        table=new_table(t.columns, kept), matched=len(kept), removed=len(t.rows) - len(kept)
    )


def _regex_failures(t: Table, rule: ingestion.RegexRule) -> list[tuple[int, str]]:
    pat: BoundedPattern = bounded_regex(rule.pattern)
    out: list[tuple[int, str]] = []
    for i, r in enumerate(t.rows):
        v = r.get(rule.column)
        if v is None:
            continue
        s = v if isinstance(v, str) else str(v)
        pat.check(s)
        if not pat.compiled.fullmatch(s):
            out.append((i, "does not match the pattern"))
    return out


def validate_dataset_bounded(
    ctx: PluginContext, inp: TableInput, cfg: ingestion.ValidateConfig
) -> ingestion.ValidateOutput:
    t = inp.table
    for rule in cfg.rules:
        require_columns(
            t, rule.columns if isinstance(rule, ingestion.UniqueRule) else [rule.column]
        )
    issues: list[Issue] = []
    results: list[ingestion.RuleResult] = []
    total = 0
    for idx, rule in enumerate(cfg.rules):
        cols = rule.columns if isinstance(rule, ingestion.UniqueRule) else [rule.column]
        if isinstance(rule, ingestion.RegexRule):
            failures = _regex_failures(t, rule)
        else:
            failures = ingestion._rule_failures(t, rule)
        total += len(failures)
        results.append(
            ingestion.RuleResult(
                index=idx, rule=rule.rule, columns=list(cols), failures=len(failures)
            )
        )
        for row, msg in failures:
            if len(issues) >= cfg.max_issues:
                break
            issues.append(Issue(code=rule.rule, message=msg, row_index=row, column=cols[0]))
    return ingestion.ValidateOutput(
        valid=total == 0, row_count=len(t.rows), issue_count=total, issues=issues, rules=results
    )


_BOUNDED = {
    "text.regex.match": (text.plugins, regex_match_bounded, ("test_bounded_regex_match",)),
    "text.extract.fields": (text.plugins, extract_fields_bounded, ("test_bounded_extract",)),
    "data.table.filter": (transform.plugins, filter_rows_bounded, ("test_bounded_filter",)),
    "data.table.validate": (
        ingestion.plugins,
        validate_dataset_bounded,
        ("test_bounded_validate",),
    ),
}
GENERIC = ("test_bounded_contract", "test_bounded_sample_executes", "test_bounded_determinism")


def _bounded(base: PluginSpec, handler: Any, tests: tuple[str, ...]) -> PluginSpec:
    ref = f"{handler.__module__}:{handler.__qualname__}"
    return replace(
        base,
        version=VERSION,
        handler=handler,
        description=(base.description + ENGINE_NOTE)[:2000],
        provenance=Provenance(
            creation_method=base.provenance.creation_method,
            author=base.provenance.author,
            source_ref=ref,
            dependencies=(("google-re2", ">=1.1,<2"),),
            test_refs=tuple(f"{TEST_FILE}::{t}" for t in (*GENERIC, *tests)),
            wraps=base.provenance.wraps,
        ),
        tags=frozenset({*base.tags, "bounded_regex"}),
    )


def plugins() -> list[PluginSpec]:
    out = []
    for pid, (factory, handler, tests) in _BOUNDED.items():
        base = next(s for s in factory() if s.plugin_id == pid and s.version == "1.0.0")
        out.append(_bounded(base, handler, tests))
    return out


__all__ = ["VERSION", "plugins"]
