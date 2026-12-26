# ruff: noqa: E501
"""Prebuilt course packs (docs/51-learning.md, "Course packs").

A pack is a versioned JSON file in `app/learning/packs/`: a syllabus (the same shape and concept
ids as a generated course) whose every lesson carries its full content. Packs are written ahead
of time, so a person can enrol and study at once, without waiting for (or paying for) generation.

Before a pack ships, every lesson passes the same structural checks as a generated lesson
(app/learning/courses.py, with no exercise allowed to fail) plus the pack rules below, and every
exercise whose language can be executed is RUN by `scripts/validate_learning_packs.py` (also
`tests/test_learning_packs.py` in CI):

- javascript / typescript: Node (TypeScript with its types stripped; erasable syntax only), with
  the app sandbox's `console.log` formatting (strings as is, other values as JSON).
  predict_output: the output equals `answer`. fix_bug: `tests` (JS boolean expressions) all pass on
  `solution` and not on `code`. write_from_memory: `tests` pass on `solution`. fill_missing: the
  filled-in code prints what `solution` prints (or passes `tests`).
- python: the same rules; `tests` are Python boolean expressions evaluated after the code runs.
- go: programs (`package main`). predict_output: stdout equals `answer`. fix_bug /
  write_from_memory: `answer` is the expected stdout; `solution` prints it, the buggy `code` does not.
- sql: SQLite. The output is every SELECT's rows, one per line, columns joined by `|`.
- any other language: no execution, so only concept_check, concept_compare and fill_missing (an
  exact-text answer) are allowed.

This module only reads and checks JSON; it never executes anything, and nothing here runs in the
API process except loading.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError

from app.learning import courses as cz

PACK_DIR = Path(__file__).parent / "packs"
PACK_ID = r"^[a-z0-9][a-z0-9-]{2,63}$"
VERSION = r"^\d{1,3}\.\d{1,3}\.\d{1,3}$"
EXECUTED = frozenset({"javascript", "typescript", "python", "go", "sql"})
# code the person's browser can run to grade a written answer (the app sandbox)
BROWSER = frozenset({"javascript", "typescript"})
CODE_KINDS = frozenset({"predict_output", "fill_missing", "fix_bug", "write_from_memory"})


class PackLesson(cz.PlanLesson):
    content: cz.Lesson


class PackModule(cz._M):
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    title: str = Field(min_length=2, max_length=120)
    kind: str = Field(default="core", pattern=r"^(core|practice)$")
    lessons: list[PackLesson] = Field(min_length=1, max_length=cz.MAX_LESSONS_PER_MODULE)


class Pack(cz._M):
    id: str = Field(pattern=PACK_ID)
    version: str = Field(pattern=VERSION)
    title: str = Field(min_length=3, max_length=120)
    summary: str = Field(min_length=20, max_length=400)
    technology: str = Field(pattern=cz.SLUG)
    technology_name: str = Field(min_length=1, max_length=80)
    category: str = Field(max_length=32)
    level: cz.Level
    objective: str = Field(min_length=10, max_length=1200)
    language: str = Field(max_length=32)
    prerequisites: list[str] = Field(default_factory=list, max_length=12)
    sources: list[cz.Source] = Field(min_length=1, max_length=12)
    modules: list[PackModule] = Field(min_length=1, max_length=cz.MAX_MODULES)


def plan_of(p: Pack) -> dict[str, Any]:
    """The syllabus part, in the generated-course plan shape."""
    return {
        "title": p.title, "technology": p.technology, "technology_name": p.technology_name,
        "category": p.category, "level": p.level, "objective": p.objective, "language": p.language,
        "prerequisites": p.prerequisites,
        "modules": [{"key": m.key, "title": m.title, "kind": m.kind, "lessons": [{"concept_id": x.concept_id, "title": x.title, "summary": x.summary} for x in m.lessons]} for m in p.modules],
        "sources": [s.model_dump() for s in p.sources],
    }  # fmt: skip


def problems(p: Pack) -> list[str]:
    """Every rule a pack breaks (empty = it may ship, once its code has been executed)."""
    out: list[str] = []
    try:
        cz.check_plan(plan_of(p))
    except cz.Bad as exc:
        out.append(f"syllabus: {exc}")
    lang = p.language.lower()
    for m in p.modules:
        for les in m.lessons:
            where = les.concept_id
            try:
                lesson, bad = cz.check_lesson(les.content.model_dump(), les.concept_id)
            except cz.Bad as exc:
                out.append(f"{where}: {exc}")
                continue
            for ex_id, why in bad.items():
                out.append(f"{where}/{ex_id}: {'; '.join(why)}")
            kinds = [e.kind for e in lesson.exercises]
            if len(lesson.flashcards) < 2:
                out.append(f"{where}: needs at least two flashcards")
            if not lesson.docs:
                out.append(f"{where}: needs an official documentation link")
            if not lesson.memory:
                out.append(f"{where}: needs a memory technique")
            if not any(k in ("concept_check", "concept_compare") for k in kinds):
                out.append(f"{where}: needs a concept check")
            if lang in EXECUTED and not any(k in CODE_KINDS for k in kinds):
                out.append(f"{where}: needs a code exercise")
            for e in lesson.exercises:
                el = (e.language or lang).lower()
                if e.kind in CODE_KINDS and e.kind != "fill_missing" and el not in EXECUTED:
                    out.append(f"{where}/{e.id}: {e.kind} in {el!r} can't be executed to verify it")
                if el == "go" and e.kind in ("fix_bug", "write_from_memory") and not e.answer:
                    out.append(
                        f"{where}/{e.id}: a Go {e.kind} needs `answer` (the expected stdout)"
                    )
    return out


def checks_for(lesson: cz.Lesson, pack_language: str) -> dict[str, dict[str, str]]:
    """Each exercise's state in an enrolled course: what the app may grade and how."""
    out: dict[str, dict[str, str]] = {}
    for e in lesson.exercises:
        el = (e.language or pack_language).lower()
        if e.kind in ("concept_check", "concept_compare"):
            out[e.id] = {"status": "passed", "detail": "checked when the course was built"}
        elif e.kind in ("predict_output", "fill_missing"):
            how = (
                "verified by running it when the course was built"
                if el in EXECUTED
                else "checked by exact comparison"
            )
            out[e.id] = {"status": "passed", "detail": f"answer {how}; graded here by comparison"}
        elif el in BROWSER:
            out[e.id] = {
                "status": "passed",
                "detail": "solution verified by running its tests; your answer runs in the sandbox",
            }
        else:
            out[e.id] = {
                "status": "not_runnable",
                "detail": f"the solution was verified by running it, but {el} can't run in your browser yet: a worked example",
            }
    return out


def _load(path: Path) -> Pack:
    try:
        return Pack.model_validate(json.loads(path.read_text("utf-8")))
    except (ValueError, ValidationError) as exc:
        raise cz.Bad(f"{path.name}: {str(exc)[:300]}") from None


@lru_cache(maxsize=1)
def all_packs() -> dict[str, Pack]:
    """Every shipped pack, by id. A file that fails is skipped here (tests fail on it)."""
    out: dict[str, Pack] = {}
    for f in sorted(PACK_DIR.glob("*.json")):
        try:
            p = _load(f)
        except cz.Bad:
            continue
        if not problems(p) and re.fullmatch(PACK_ID, f.stem) and f.stem == p.id:
            out[p.id] = p
    return out


def summary(p: Pack) -> dict[str, Any]:
    lessons = [x for m in p.modules for x in m.lessons]
    lang = p.language.lower()
    exs = [e for x in lessons for e in x.content.exercises]
    graded = sum(
        1
        for x in lessons
        for st in checks_for(x.content, lang).values()
        if st["status"] == "passed"
    )
    return {
        "id": p.id, "version": p.version, "title": p.title, "summary": p.summary, "technology": p.technology,
        "technology_name": p.technology_name, "category": p.category, "level": p.level, "language": lang,
        "prerequisites": p.prerequisites, "modules": len(p.modules), "lessons": len(lessons),
        "exercises": len(exs), "graded_here": graded, "runs_here": lang in BROWSER,
        "executed": lang in EXECUTED,
        "syllabus": [{"key": m.key, "title": m.title, "lessons": [x.title for x in m.lessons]} for m in p.modules],
    }  # fmt: skip
