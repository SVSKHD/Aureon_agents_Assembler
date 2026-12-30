"""constraints.txt: one exact version for every package, the same everywhere it is installed."""

import importlib.metadata as md
import json
import re
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parent.parent


def _name(x: str) -> str:
    return re.sub(r"[-_.]+", "-", x).lower()


def _locked() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (ROOT / "constraints.txt").read_text().splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            assert _name(name) not in out, f"{name} is listed twice"
            out[_name(name)] = version
    return out


def _needed(name: str, extras: set[str], seen: set[tuple[str, frozenset[str]]]) -> None:
    key = (_name(name), frozenset(extras))
    if key in seen:
        return
    seen.add(key)
    for text in md.requires(name) or []:
        r = Requirement(text)
        if r.marker is None or any(r.marker.evaluate({"extra": e}) for e in extras or {""}):
            _needed(r.name, set(r.extras), seen)


def test_every_dependency_is_locked() -> None:
    seen: set[tuple[str, frozenset[str]]] = set()
    _needed("aureon-agentic", {"dev"}, seen)
    missing = {n for n, _ in seen} - set(_locked()) - {"aureon-agentic"}
    assert not missing, f"add to constraints.txt: {sorted(missing)}"


def test_the_plugin_lock_names_the_same_versions() -> None:
    lock = json.loads((ROOT / "app/plugins/catalogue.lock.json").read_text())
    locked = _locked()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for name, version in (node.get("distributions") or {}).items():
                assert locked.get(_name(name)) == version, name
            for child in node.values():
                walk(child)

    walk(lock)


def test_every_install_uses_the_lock() -> None:
    files = [ROOT / "Dockerfile", ROOT / "scripts/ops/test-baseline.Dockerfile"]
    # Not nightly.yml: a pull request that changes it also runs it, and its jobs have the names of
    # the required checks, so a red nightly run would block that pull request.
    workflows = (ROOT / ".github/workflows").glob("*.yml")
    files += [f for f in workflows if f.name != "nightly.yml"]
    for f in files:
        for line in f.read_text().splitlines():
            if re.search(r'pip install .*(\s\.$|"?\.\[dev\])', line):
                assert "-c constraints.txt" in line, f"{f.name}: {line.strip()}"
