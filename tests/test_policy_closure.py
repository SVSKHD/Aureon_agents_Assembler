"""Closure checksums and the committed catalogue lock (P2-D1, app/plugins/closure.py).

`test_catalogue_lock_is_current` is the guard: changing the code a built-in plugin runs
(its handler module or any app.* module it imports) without bumping the version and
regenerating app/plugins/catalogue.lock.json fails here
(`python -m app.plugins.closure --write` after the bump)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.plugins import closure as cl
from app.plugins import registry
from app.plugins.library import builtin_plugins

ROOT = Path(__file__).resolve().parents[1]


def test_catalogue_lock_is_current() -> None:
    check = cl.check_lock(builtin_plugins(), cl.load_lock())
    assert check.ok, (
        f"closure changed without a version bump + lock update: changed={check.changed} "
        f"missing={check.missing} stale={check.stale}; bump the version and run "
        "`python -m app.plugins.closure --write`"
    )


def test_lock_entries_are_self_consistent() -> None:
    lock = cl.load_lock()
    assert lock, "app/plugins/catalogue.lock.json is missing"
    for ref, entry in lock.items():
        assert cl.lock_closure_checksum(entry) == entry["closure_checksum"], ref
        assert entry["root"] and entry["modules"], ref


def test_lock_file_is_rendered_canonically() -> None:
    text = cl.LOCK_PATH.read_text()
    assert text == cl.render_lock({"format": cl.LOCK_FORMAT, "plugins": cl.load_lock()})


def test_closure_content() -> None:
    spec = next(s for s in builtin_plugins() if s.ref == "text.regex.match@1.0.0")
    c = cl.closure_for_spec(spec)
    assert c is not None
    want = {"app.plugins.library.text", "app.plugins.library.common", "app.plugins.contract"}
    assert want <= set(c.modules)
    # the library package is reached as a parent only: its import-time code, not its
    # function-local imports of every other library module
    assert c.modules["app.plugins.library"].startswith("init:")
    assert "app.plugins.library.analysis" not in c.modules
    assert "pydantic" in c.distributions and c.python == cl.PYTHON
    # the bounded versions pin RE2 by distribution version
    b = next(s for s in builtin_plugins() if s.ref == "text.regex.match@1.1.0")
    cb = cl.closure_for_spec(b)
    assert cb is not None and "google-re2" in cb.distributions
    assert "app.plugins.library.regex_engine" in cb.modules


def test_closure_is_deterministic_across_processes() -> None:
    spec = next(s for s in builtin_plugins() if s.ref == "data.table.filter@1.1.0")
    here = cl.closure_checksum(spec)
    code = (
        "from app.plugins.library import builtin_plugins; from app.plugins import closure as c; "
        "print(c.closure_checksum(next(s for s in builtin_plugins() "
        "if s.ref == 'data.table.filter@1.1.0')))"
    )
    outs = set()
    for seed in ("0", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT)}
        r = subprocess.run(
            [sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True,
            check=True, timeout=120,
        )  # fmt: skip
        outs.add(r.stdout.strip())
    assert outs == {here}


# --- change detection on a throwaway repository ---------------------------------------------


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A miniature `app` package on disk; the closure reads it instead of the real one."""
    files = {
        "app/__init__.py": "",
        "app/plugins/__init__.py": "X = 1\n\ndef helper():\n    import app.plugins.unused\n",
        "app/plugins/unused.py": "U = 1\n",
        "app/plugins/handler.py": (
            "from app.plugins import dep\nimport json\nimport pydantic\n\n"
            "def run(ctx, i, c):\n    return dep.f()\n"
        ),
        "app/plugins/dep.py": "def f():\n    return 1\n",
    }
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    monkeypatch.setattr(cl, "_REPO_ROOT", tmp_path)
    cl.clear_caches()
    yield tmp_path
    cl.clear_caches()


def _spec(ref: str = "fake.plugin@1.0.0") -> Any:
    def run() -> None: ...

    run.__module__ = "app.plugins.handler"
    pid, _, ver = ref.partition("@")
    return SimpleNamespace(ref=ref, plugin_id=pid, version=ver, handler=run)


def _sum() -> str:
    cl.clear_caches()
    return cl.compute_closure("app.plugins.handler").checksum


def test_closure_follows_imports_and_parents(fake_repo: Path) -> None:
    c = cl.compute_closure("app.plugins.handler")
    assert set(c.modules) == {"app", "app.plugins", "app.plugins.handler", "app.plugins.dep"}
    assert c.modules["app.plugins"].startswith("init:")
    assert "app.plugins.unused" not in c.modules  # only a function-local import of a parent
    assert set(c.distributions) == {"pydantic"}  # json is stdlib (pinned by PYTHON)


def test_a_change_anywhere_in_the_closure_changes_the_checksum(fake_repo: Path) -> None:
    base = _sum()
    (fake_repo / "app/plugins/dep.py").write_text("def f():\n    return 2\n")
    changed = _sum()
    assert changed != base
    # a parent package's function bodies never run on import: not part of the closure...
    init = fake_repo / "app/plugins/__init__.py"
    init.write_text("X = 1\n\ndef helper():\n    return 'different'\n")
    assert _sum() == changed
    # ...its module-level code is
    init.write_text("X = 2\n\ndef helper():\n    return 'different'\n")
    assert _sum() != changed


def test_lock_check_flags_code_changes_without_a_bump(fake_repo: Path) -> None:
    spec = _spec()
    lock = cl.build_lock([spec])["plugins"]
    assert cl.check_lock([spec], lock).ok
    (fake_repo / "app/plugins/dep.py").write_text("def f():\n    return 3\n")
    cl.clear_caches()
    check = cl.check_lock([spec], lock)
    assert check.changed == ["fake.plugin@1.0.0"] and not check.ok
    # the fix: a new version (and the lock regenerated)
    bumped = _spec("fake.plugin@1.0.1")
    assert cl.check_lock([bumped], cl.build_lock([bumped])["plugins"]).ok
    stale = cl.check_lock([bumped], lock)
    assert stale.missing == ["fake.plugin@1.0.1"] and stale.stale == ["fake.plugin@1.0.0"]


def test_hand_edited_lock_is_detected() -> None:
    entry = dict(next(iter(cl.load_lock().values())))
    entry["modules"] = {**entry["modules"], "app.evil": "0" * 64}
    assert cl.lock_closure_checksum(entry) != entry["closure_checksum"]


def test_closure_verdicts_drive_integrity(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = next(s for s in builtin_plugins() if s.ref == "text.regex.match@1.1.0")
    v = registry.closure_verdict(spec)
    assert v.problem is None and v.record == v.current
    row = SimpleNamespace(plugin_id=spec.plugin_id, version=spec.version, closure_checksum=None)
    assert registry.builtin_integrity(row, spec) is None  # nothing recorded yet
    row.closure_checksum = v.current
    assert registry.builtin_integrity(row, spec) is True
    row.closure_checksum = "0" * 64  # recorded by another build of the code
    assert registry.builtin_integrity(row, spec) is False
    # code that differs from the lock: never executable, never recorded
    lock = dict(cl.load_lock())
    lock[spec.ref] = {**lock[spec.ref], "modules": {"app": "0" * 64}}
    monkeypatch.setattr(cl, "_lock_cached", lambda: lock)
    v2 = registry.closure_verdict(spec)
    assert v2.problem == "lock_mismatch" and v2.record is None
    row.closure_checksum = v.current
    assert registry.builtin_integrity(row, spec) is False


def test_cli_check_passes() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "app.plugins.closure", "--check"],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True,
        timeout=120, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stdout + r.stderr


def test_dependency_drift_is_reported_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rebuilt image with another third-party version keeps the reviewed code executable:
    the recorded value is the code checksum; the drift is reported by the verdict (and by
    `--check-distributions` in CI)."""
    spec = next(s for s in builtin_plugins() if s.ref == "text.regex.match@1.1.0")
    v = registry.closure_verdict(spec)
    row = SimpleNamespace(plugin_id=spec.plugin_id, version=spec.version, closure_checksum=v.record)
    assert registry.builtin_integrity(row, spec) is True
    lock = dict(cl.load_lock())
    entry = dict(lock[spec.ref])
    entry["distributions"] = {**entry["distributions"], "pydantic": "0.0.0-other"}
    entry["closure_checksum"] = cl.lock_closure_checksum(entry)
    lock[spec.ref] = entry
    monkeypatch.setattr(cl, "_lock_cached", lambda: lock)
    drifted = registry.closure_verdict(spec)
    assert drifted.problem == "dependency_drift"
    assert drifted.record == drifted.current == v.record  # same code, same recorded value
    assert registry.builtin_integrity(row, spec) is True
