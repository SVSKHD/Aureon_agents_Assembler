"""Workstream A, pure parts: normalisation, the requirement key, parameter extraction, the
vocabulary (checked against the INSTALLED plugin catalogue and the demo workflows) and the
outcome/AI decision. No database, no model."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.builder import resolver as r
from app.builder import vocabulary as V
from app.builder.contracts import (
    AiBlock,
    AiMode,
    AiReason,
    Ambiguity,
    CapabilityGap,
    CapabilityNeed,
    Outcome,
    PluginMatch,
    WorkflowMatch,
)
from app.plugins import catalogue, demos


@pytest.fixture(scope="module")
def catalogue_caps() -> set[str]:
    catalogue.install(None)
    try:
        return {t for s in catalogue.current().specs() for t in s.capabilities}
    finally:
        catalogue.install(None)


def _exists(tag: str, caps: set[str]) -> bool:
    return any(c == tag or c.startswith(tag + ".") for c in caps)


# --------------------------------------------------------------------------- normalize


def test_normalize_is_deterministic_and_idempotent() -> None:
    raw = "  Compare   PRODUCT prices!!  in Shop_A.CSV; top_n=5, 12.5% (EUR)… "
    n = r.normalize(raw)
    assert n == "compare product prices in shop_a.csv top_n=5 12.5% eur"
    assert r.normalize(n) == n
    assert r.normalize(raw) == n


def test_normalize_drops_punctuation_and_control_characters() -> None:
    assert r.normalize("entry/exit\tnon-stop\x00\x01x") == "entry exit non stop x"
    assert r.normalize("\uff23\uff33\uff36") == "csv"  # fullwidth letters, NFKC
    assert r.normalize("") == ""


# --------------------------------------------------------------------------- requirement key

DEMO_G_TEXTS = (
    "Compare product prices in shop_a.csv, convert to EUR and show the top 5",
    "Compare product prices in shop-b.csv, convert to GBP and show the top 10",
    "Compare product prices in winter-sale.v2.csv, convert to USD and show the top 3",
    "compare PRODUCT prices in q3_2026.csv; convert to INR and show the top 25!",
    "Compare product prices in x.csv, convert to JPY and show the top 1",
)


def test_key_is_stable_across_parameter_value_variations() -> None:
    keys = {
        r.requirement_key(t, {"products_csv": f"name,price\nitem{i},{i}"})
        for i, t in enumerate(DEMO_G_TEXTS)
    }
    assert len(keys) == 1
    assert len(next(iter(keys))) == 64


def test_key_differs_when_meaning_or_param_names_change() -> None:
    base = r.requirement_key(DEMO_G_TEXTS[0], {"products_csv": "a"})
    assert r.requirement_key(DEMO_G_TEXTS[0], {"products_csv": "zzz"}) == base
    assert r.requirement_key(DEMO_G_TEXTS[0], {"products_csv": 1}) != base  # type differs
    assert r.requirement_key(DEMO_G_TEXTS[0], {"flights_json": "a"}) != base  # name differs
    assert r.requirement_key(DEMO_G_TEXTS[0], {}) != base
    other = DEMO_G_TEXTS[0].replace(".csv", ".xlsx")
    assert r.requirement_key(other, {"products_csv": "a"}) != base  # a format, not a value
    assert r.requirement_key("Compare flight prices", {}) != r.requirement_key(
        "Compare product prices", {}
    )


def test_key_text_placeholders() -> None:
    t = 'Rank "Paris" trips in trips.json, threshold=0.7, under 3 hours, daily, to EUR, 4h candles'
    assert r.key_text(t) == (
        "rank _str_ trips in _file_json_ threshold=_val_ under _num_ hours _interval_ "
        "to _cur_ _interval_ candles"
    )


# --------------------------------------------------------------------------- extraction


def test_extraction_records_source_and_span() -> None:
    t = 'Compare flights.json non-stop flights under $500, top 3, column "price", to EUR, k=v2'
    ex = r.extract_params(t)
    got = {p.name: p for p in ex.params}
    assert got["file"].value == "flights.json"
    assert got["prefer_nonstop"].value is True
    assert got["max_price"].value == 500
    assert got["top_n"].value == 3
    assert got["column"].value == "price"
    assert got["target_currency"].value == "EUR"
    assert got["k"].value == "v2"
    for p in ex.params:
        assert p.source == "text"
        assert p.span is not None
        a, b = p.span
        assert 0 <= a < b <= len(t)
    assert t[slice(*got["max_price"].span)] == "500"
    assert t[slice(*got["column"].span)] == "price"
    assert t[slice(*got["target_currency"].span)] == "EUR"
    assert not ex.ambiguities


def test_structured_params_win_over_text() -> None:
    ex = r.extract_params("show the top 5", {"top_n": 9})
    tops = [p for p in ex.params if p.name == "top_n"]
    assert len(tops) == 1
    assert tops[0].value == 9
    assert tops[0].source == "structured"
    assert tops[0].span is None


def test_conflicting_values_are_an_ambiguity() -> None:
    ex = r.extract_params("budget of 500 and a budget of 700, top 3 and top 4")
    kinds = {a.kind for a in ex.ambiguities}
    assert kinds == {"parameter"}
    opts = sorted(a.options for a in ex.ambiguities)
    assert opts == [["3", "4"], ["500", "700"]]
    # the same value twice is not a conflict
    assert not r.extract_params("top 3 ... top 3").ambiguities


def test_interval_words() -> None:
    one = {p.name: p.value for p in r.extract_params("resample hourly candles to daily").params}
    assert one["interval"] == "1d"  # the "to daily" target wins over the source word
    plain = {p.name: p.value for p in r.extract_params("weekly candles").params}
    assert plain["interval"] == "1w"
    assert r.extract_params("hourly or daily, not sure").ambiguities[0].options == ["1h", "1d"]


def test_currency_roles() -> None:
    got = {p.name: p.value for p in r.extract_params("convert from usd to EUR; GBP, INR").params}
    assert got["source_currency"] == "USD"
    assert got["target_currency"] == "EUR"
    assert got["currencies"] == ["GBP", "INR"]


# --------------------------------------------------------------------------- vocabulary


def test_every_lexicon_tag_exists_in_the_installed_catalogue(catalogue_caps: set[str]) -> None:
    assert catalogue_caps, "the built-in catalogue is not installed"
    missing = sorted(t for t in V.lexicon_tags() if not _exists(t, catalogue_caps))
    assert missing == []


def test_known_gap_capabilities_have_no_plugin(catalogue_caps: set[str]) -> None:
    for g in V.KNOWN_GAPS:
        assert not _exists(g.gap.capability, catalogue_caps), g.gap.capability
        assert not any(c.startswith(g.gap.capability) for c in catalogue_caps)
        if not g.gap.generation_allowed:
            assert g.gap.refusal


def test_refused_gaps_are_the_policy_ones() -> None:
    refused = {g.gap.key for g in V.KNOWN_GAPS if not g.gap.generation_allowed}
    assert refused == {"trade_execution", "broker_connection", "research_backtest"}


def test_phrases_are_normalised_and_unique() -> None:
    phrases: list[str] = [t.phrase for t in V.LEXICON]
    phrases += [p for g in V.KNOWN_GAPS for p in g.phrases]
    phrases += list(V.FLAG_PHRASES)
    for p in phrases:
        assert r.normalize(p) == p, p
    dupes = sorted({p for p in phrases if phrases.count(p) > 1})
    assert dupes == []


def test_patterns_point_at_demo_workflows_and_their_inputs() -> None:
    for p in V.KNOWN_PATTERNS:
        for wid in p.workflow_ids:
            if wid in demos.DEFINITIONS_V2:
                declared = set(demos.DEFINITIONS_V2[wid].get("inputs") or {})
                assert set(p.input_aliases) <= declared | {
                    n for m in p.v1_inputs.values() for n in m
                }
                assert demos.CONTENT_INPUT_V2[wid] in p.input_aliases
            else:
                assert wid in demos.DEFINITIONS
                assert set(p.v1_inputs[wid].values()) == {demos.CONTENT_STEP[wid]}


def _workflow_caps(wid: str) -> set[str]:
    cat = {s.ref: s for s in catalogue.load_builtin_catalogue()}
    defn = demos.DEFINITIONS_V2.get(wid) or demos.DEFINITIONS[wid]
    return {t for st in defn["steps"] for t in cat[st["plugin"]].capabilities}


def test_pattern_coverage_rule_on_the_real_demo_pins() -> None:
    pat = next(p for p in V.KNOWN_PATTERNS if p.id == "product_comparison")
    caps = _workflow_caps(demos.PRODUCTS_V2) | set(pat.covers)
    demo_a = r.analyse("Compare product prices from a CSV, convert them to EUR and rank them")
    assert all(r.covered(t, caps) for t in demo_a.needs)
    demo_b = r.analyse(
        "ingest an Excel or CSV of products, normalise prices, compare, rank, chart and report"
    )
    lacking = {t for t in demo_b.needs if not r.covered(t, caps)}
    assert lacking == {"table.parse.excel", "report.chart.data"}


# --------------------------------------------------------------------------- analysis


def test_analyse_longest_phrase_and_export_rule() -> None:
    a = r.analyse("load sales.xlsx, show summary statistics and export the ranked rows to csv")
    assert list(a.needs) == [
        "table.parse.excel",
        "analysis.stats.summary",
        "analysis.rank",
        "report.export.csv",
    ]
    assert "table.parse.csv" not in a.needs
    assert a.needs["analysis.stats.summary"] == ["summary statistics"]


def test_analyse_gaps_patterns_and_unmatched() -> None:
    a = r.analyse("Analyse the sentiment of these reviews and translate them, zorblax")
    assert set(a.gaps) == {"text_sentiment", "text_translate"}
    assert a.needs == {}
    assert a.patterns == {}
    assert a.unmatched == ["zorblax"]
    t = r.analyse("evaluate entry/exit points of the rsi setups on daily candles")
    assert "research_setup_evaluate" in t.gaps
    assert "research.indicator.rsi" in t.needs
    assert "trading_research" in t.patterns


def test_novel_composition() -> None:
    assert not r.novel_composition(["table.parse.csv", "analysis.rank", "report.json"])
    assert not r.novel_composition(["table.parse.csv", "research.indicator.rsi"])
    assert r.novel_composition(["research.indicator.rsi", "geo.route.order"])


# --------------------------------------------------------------------------- decide


def _wf(via: str = "pattern", score: float = 0.9, missing: list[str] | None = None):
    return WorkflowMatch(
        workflow_id="demo.x",
        version=1,
        title="x",
        score=score,
        via=via,  # type: ignore[arg-type]
        missing_inputs=missing or [],
        python_only=True,
    )


def _need(tag: str = "table.parse.csv") -> CapabilityNeed:
    pm = PluginMatch(
        ref="data.csv.parse@1.0.0",
        plugin_id="data.csv.parse",
        version="1.0.0",
        name="Parse CSV",
        capabilities=[tag],
        matched=[tag],
        exact=True,
        score=1.0,
        lifecycle="active",
        execution_mode="inproc",
        side_effect="none",
    )
    return CapabilityNeed(capability=tag, terms=["x"], status="available", plugins=[pm])


def _gap(allowed: bool = True) -> CapabilityGap:
    return CapabilityGap(
        key="g",
        capability="x.y",
        title="t",
        description="d",
        reason="r",
        generation_allowed=allowed,
        refusal=None if allowed else "no",
    )


AMB = Ambiguity(kind="parameter", message="m", options=["1", "2"])


@pytest.mark.parametrize(
    ("kw", "outcome", "reasons"),
    [
        ({"workflows": [_wf()]}, Outcome.reuse_workflow, []),
        ({"workflows": [_wf(missing=["products_csv"])]}, Outcome.needs_parameters, []),
        ({"workflows": [_wf(via="catalogue", score=0.4)], "needs": [_need()]}, Outcome.compose, []),
        ({"needs": [_need()]}, Outcome.compose, []),
        (
            {"workflows": [_wf()], "ambiguities": [AMB]},
            Outcome.ambiguous,
            ["ambiguous_requirement"],
        ),
        ({"gaps": [_gap()]}, Outcome.capability_gap, ["missing_capability"]),
        ({"gaps": [_gap(False)]}, Outcome.capability_gap, []),
        ({}, Outcome.needs_ai_design, ["no_known_pattern"]),
        (
            {"needs": [_need("research.indicator.rsi"), _need("geo.route.order")]},
            Outcome.needs_ai_design,
            ["novel_composition"],
        ),
    ],
)
def test_decide_outcomes(kw: dict, outcome: Outcome, reasons: list[str]) -> None:
    args = {"workflows": [], "needs": [], "gaps": [], "ambiguities": [], **kw}
    got, ai = r.decide(**args, ai_mode=AiMode.allowed, ai_block=None)
    assert got == outcome
    assert [x.value for x in ai.reasons] == reasons
    assert ai.needed == bool(reasons)
    assert ai.allowed == bool(reasons)
    assert ai.blocked_by is None
    assert ai.explanation


def test_decide_ai_blocking() -> None:
    base = {"workflows": [], "needs": [], "gaps": [_gap()], "ambiguities": []}
    _, off = r.decide(**base, ai_mode=AiMode.off, ai_block=AiBlock.budget_exhausted)
    assert (off.needed, off.allowed, off.blocked_by) == (True, False, AiBlock.request_ai_off)
    assert "AI is off" in off.explanation
    _, budget = r.decide(**base, ai_mode=AiMode.allowed, ai_block=AiBlock.budget_exhausted)
    assert (budget.allowed, budget.blocked_by) == (False, AiBlock.budget_exhausted)
    _, ok = r.decide(**base, ai_mode=AiMode.allowed, ai_block=None)
    assert ok.allowed and ok.reasons == [AiReason.missing_capability]
    # not needed: never blocked, whatever the mode
    _, reuse = r.decide(
        workflows=[_wf()], needs=[], gaps=[], ambiguities=[], ai_mode=AiMode.off, ai_block=None
    )
    assert (reuse.needed, reuse.allowed, reuse.blocked_by) == (False, False, None)
    assert reuse.explanation == "Existing approved workflow demo.x v1 covers this; no AI needed."


def test_resolver_never_imports_a_model_path() -> None:
    for mod in (r, V):
        tree = ast.parse(Path(str(mod.__file__)).read_text())
        names: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names.append(node.module or "")
        assert not [n for n in names if n.startswith(("app.ai", "anthropic", "openai"))], names
