"""The bounded regex engine (P2-D3): the 1.1.0 versions of text.regex.match,
text.extract.fields, data.table.filter and data.table.validate run on RE2 (linear time).

These are the `test_refs` the 1.1.0 specs declare (app/plugins/library/bounded.py): the
generic contract/sample/determinism tests plus one behaviour test per plugin. Pure: no
database, no network, no AI."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import pytest

from app.plugins.contract import PluginContext, PluginError, contract_problems, source_checksum
from app.plugins.library import bounded, builtin_plugins
from app.plugins.library.regex_engine import ENGINE, MAX_SCAN_CHARS, bounded_regex
from tests import test_plugins_library_unit as lib

pytest.importorskip("re2")

BOUNDED = {s.plugin_id: s for s in builtin_plugins() if s.version == bounded.VERSION}
BOUNDED.pop("orch.freefall.task.cancel", None)  # the stop bump (tests/test_policy_stop_*)
OLD = {s.plugin_id: s for s in builtin_plugins() if s.version == "1.0.0"}
IDS = sorted(BOUNDED)


def run(
    pid: str, inp: dict[str, Any], cfg: dict[str, Any] | None = None, *, old: bool = False
) -> Any:
    spec = (OLD if old else BOUNDED)[pid]
    assert spec.handler is not None
    ctx = PluginContext(
        execution_id=uuid.UUID(int=1), correlation_id=uuid.UUID(int=2), plugin_ref=spec.ref
    )
    out = spec.handler(
        ctx, spec.input_model.model_validate(inp), spec.config_model.model_validate(cfg or {})
    )
    assert isinstance(out, spec.output_model)
    dumped = out.model_dump(mode="json")
    spec.output_model.model_validate(json.loads(json.dumps(dumped, allow_nan=False)))
    return dumped


def refused(pid: str, inp: dict[str, Any], cfg: dict[str, Any]) -> str:
    with pytest.raises(PluginError) as e:
        run(pid, inp, cfg)
    return e.value.code


def test_the_four_regex_plugins_are_bumped() -> None:
    assert IDS == [
        "data.table.filter",
        "data.table.validate",
        "text.extract.fields",
        "text.regex.match",
    ]
    assert ENGINE == "re2"


# --- generic (declared by every 1.1.0 spec) ---------------------------------------------------


@pytest.mark.parametrize("pid", IDS)
def test_bounded_contract(pid: str) -> None:
    new, old = BOUNDED[pid], OLD[pid]
    assert contract_problems(new) == []
    # same schemas and declared contract; a new checksum, so a new version
    assert new.schemas() == old.schemas()
    assert (new.side_effect, new.determinism, new.execution_mode) == (
        old.side_effect, old.determinism, old.execution_mode,
    )  # fmt: skip
    assert source_checksum(new) != source_checksum(old)
    assert "bounded_regex" in new.tags
    assert ("google-re2", ">=1.1,<2") in new.provenance.dependencies
    assert all(r.startswith(bounded.TEST_FILE + "::") for r in new.provenance.test_refs)
    names = {r.split("::")[1] for r in new.provenance.test_refs}
    assert names <= set(globals())  # every declared test exists in this module


@pytest.mark.parametrize("pid", IDS)
def test_bounded_sample_executes(pid: str) -> None:
    inp, cfg = lib.SAMPLES[pid]
    # same answer as 1.0.0 on the Phase 2 samples
    assert run(pid, inp, cfg) == run(pid, inp, cfg, old=True)


@pytest.mark.parametrize("pid", IDS)
def test_bounded_determinism(pid: str) -> None:
    inp, cfg = lib.SAMPLES[pid]
    assert run(pid, inp, cfg) == run(pid, inp, cfg)


# --- per plugin -------------------------------------------------------------------------------


def test_bounded_regex_match() -> None:
    out = run("text.regex.match", {"texts": lib.TEXTS}, {"pattern": r"\d{4}", "mode": "findall"})
    assert out["results"][0]["matches"] == ["1234", "1234"] and out["matched_count"] == 2
    full = run(
        "text.regex.match",
        {"table": lib.PRODUCTS},
        {"column": "sku", "pattern": "[AB]\\d+", "mode": "fullmatch"},
    )
    assert [r["matched"] for r in full["table"]["rows"]] == [True] * 5 + [False] * 3
    ci = run("text.regex.match", {"texts": ["ABC"]}, {"pattern": "abc", "flags": ["ignorecase"]})
    assert ci["results"][0]["matched"]
    # patterns 1.0.0 refused as unsafe now run, in linear time
    for p in ("(a+)+$", "(a*)*b", "(a|aa)+$", "(.*)*", "a+b+c+d+e+f+g+h+i+j"):
        run("text.regex.match", {"texts": ["aaaa"]}, {"pattern": p})
    # RE2 has no backreferences / lookaround: refused, never run on a backtracking engine
    for p in ("(a)\\1", "(?=a)a", "(?<!x)a", "a++b"):
        assert refused("text.regex.match", {"texts": ["a"]}, {"pattern": p}) == "unsupported_regex"
    assert refused("text.regex.match", {"texts": ["a"]}, {"pattern": "(unclosed"}) == "bad_regex"
    with pytest.raises(PluginError) as e:  # the input models cap items below this anyway
        bounded_regex("a").check("a" * (MAX_SCAN_CHARS + 1))
    assert e.value.code == "text_too_long_for_pattern"


def test_bounded_extract() -> None:
    out = run("text.extract.fields", *lib.SAMPLES["text.extract.fields"])
    assert out["fields"] == ["order", "status"]
    allm = run(
        "text.extract.fields",
        {"texts": ["a=1 b=2 c=3"]},
        {"pattern": r"(?P<k>[a-z])=(?P<v>\d)", "all_matches": True},
    )
    assert [m["k"] for m in allm["results"][0]] == ["a", "b", "c"]
    assert refused("text.extract.fields", {"texts": ["x"]}, {"pattern": "(\\d+)"}) == "bad_regex"


def test_bounded_filter() -> None:
    pid = "data.table.filter"
    rx = run(
        pid, {"table": lib.PRODUCTS}, {"where": {"column": "sku", "op": "matches", "value": "^B"}}
    )
    old = run(
        pid, {"table": lib.PRODUCTS}, {"where": {"column": "sku", "op": "matches", "value": "^B"}},
        old=True,
    )  # fmt: skip
    assert rx == old and rx["matched"] == 2
    ci = run(
        pid,
        {"table": lib.PRODUCTS},
        {"where": {"column": "sku", "op": "matches", "value": "^b", "case_sensitive": False}},
    )
    assert ci["matched"] == 2
    q = {"column": "sku", "op": "matches", "value": "(a)\\1"}
    assert refused(pid, {"table": lib.PRODUCTS}, {"where": q}) == "unsupported_regex"


def test_bounded_validate() -> None:
    rules = {"rules": [{"rule": "regex", "column": "sku", "pattern": r"[A-C]\d{3}"},
                       {"rule": "required", "column": "qty"}]}  # fmt: skip
    new = run("data.table.validate", {"table": lib.PRODUCTS}, rules)
    assert new == run("data.table.validate", {"table": lib.PRODUCTS}, rules, old=True)
    # 1.0.0 refused this as unsafe_regex; 1.1.0 evaluates it in linear time
    evil = {"rules": [{"rule": "regex", "column": "sku", "pattern": "(a+)+$"}]}
    assert run("data.table.validate", {"table": lib.PRODUCTS}, evil)["issue_count"] == 8


# --- the engine -------------------------------------------------------------------------------


def test_pathological_patterns_are_linear() -> None:
    """(a+)+$ against 'a'*n + 'b' is exponential on a backtracking engine; RE2 is linear:
    10x the input costs ~10x the time, never more than a fraction of a second here."""
    pat = bounded_regex("(a+)+$")

    def cost(n: int) -> float:
        s = "a" * n + "b"
        t = time.perf_counter()
        for _ in range(5):
            assert pat.compiled.search(s) is None
        return time.perf_counter() - t

    small, big = cost(9_000), cost(90_000)
    assert big < 2.0
    assert big < max(small, 1e-4) * 60  # linear with generous noise (exponential: never ends)


def test_engine_refusals_never_echo_the_pattern() -> None:
    with pytest.raises(PluginError) as e:
        bounded_regex("(?<secret>x")
    assert "secret" not in e.value.message
    with pytest.raises(PluginError) as e2:
        bounded_regex("a", ("bogus",))
    assert e2.value.code == "bad_regex"
    with pytest.raises(PluginError):
        bounded_regex("")
    with pytest.raises(PluginError) as e3:
        bounded_regex("x", need_groups=True)
    assert e3.value.code == "bad_regex"


def test_old_versions_keep_their_behaviour() -> None:
    # 1.0.0 is immutable (workflows pin it): it still refuses what it refused before
    with pytest.raises(PluginError) as e:
        run("text.regex.match", {"texts": ["a"]}, {"pattern": "(a+)+$"}, old=True)
    assert e.value.code == "unsafe_regex"
