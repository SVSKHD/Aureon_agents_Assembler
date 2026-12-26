"""Shipped course packs (app/learning/packs/): every file is a valid pack whose executable
exercises really produce their answers (scripts/validate_learning_packs.py runs them)."""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from app.learning import catalog
from app.learning import packs as pk

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted(pk.PACK_DIR.glob("*.json"))
PRIORITY = {
    *("javascript", "typescript", "python", "go", "react", "vue", "nodejs", "sql"),
    *("docker", "jenkins", "system-design", "ai-engineering"),
}


def _validator():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(
        "vlp", ROOT / "scripts" / "validate_learning_packs.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_file_ships_and_covers_the_priority_technologies() -> None:
    shipped = pk.all_packs()
    assert {f.stem for f in FILES} == set(shipped), "a pack file failed its checks"
    assert {p.technology for p in shipped.values()} >= PRIORITY
    for p in shipped.values():
        assert catalog.get(p.technology) is not None, p.technology
        s = pk.summary(p)
        assert s["lessons"] >= 6 and s["graded_here"] > 0


def test_pack_summary_says_what_runs_in_the_browser() -> None:
    by = {p.id: pk.summary(p) for p in pk.all_packs().values()}
    assert by["javascript-foundations"]["runs_here"] and by["typescript-foundations"]["runs_here"]
    assert not by["python-foundations"]["runs_here"] and by["python-foundations"]["executed"]
    assert not by["docker-foundations"]["executed"]


@pytest.mark.skipif(not shutil.which("node"), reason="node is needed to run the JS exercises")
@pytest.mark.parametrize("path", FILES, ids=[f.stem for f in FILES])
def test_exercises_execute_to_their_answers(path: Path) -> None:
    lang = json.loads(path.read_text())["language"]
    if lang == "go" and not shutil.which("go"):
        pytest.fail("go is required to validate the Go pack")
    assert _validator().validate_file(path) == []


def test_validator_catches_a_wrong_answer(tmp_path: Path) -> None:
    src = pk.PACK_DIR / "javascript-foundations.json"
    data = json.loads(src.read_text())
    for m in data["modules"]:
        for les in m["lessons"]:
            for e in les["content"]["exercises"]:
                if e["kind"] == "predict_output":
                    e["answer"] = e["answer"] + " (wrong)"
    f = tmp_path / "javascript-foundations.json"
    f.write_text(json.dumps(data))
    if not shutil.which("node"):
        pytest.skip("node is needed")
    assert any("answer says" in x for x in _validator().validate_file(f))
