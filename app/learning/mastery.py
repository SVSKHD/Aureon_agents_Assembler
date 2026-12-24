"""Mastery and dashboard indicators from evidence (docs/51-learning.md). Pure and deterministic.

Every number the Learning dashboard shows is computed here from `learning.evidence` rows; no LLM,
no stored score, no time-spent or lessons-opened credit. `now` is always passed in.

Credit of one evidence row (0..1):
    score (pass = the score the checker gave; fail = its partial score, usually 0)
    * hints      max(0.3, 1 - 0.2 * hints_used)
    * solution   0 when the solution was shown
    * mode       mentor 0.7 (guided), practice 1, exam 1
Its weight in an average: verifier (tests/exact 1, ai 0.8, self 0.5) * recency (half-life 60 days).

Skills (the activity decides the skill; the client never picks one):
    understanding    concept_check, predict_output, concept_compare, teach_back
    recall           flashcard, reverse_card, fill_missing, write_from_memory, code_completion
    application      learn_by_doing, build, speed
    debugging        fix_bug, code_detective, incident
    problem_solving  challenge, system_design, reverse_engineering, mock_interview
    retention        any recall / application / debugging evidence on a concept made at least
                     RETENTION_GAP days after that concept's first pass (a later, independent
                     recall), so memorising today never counts as retention.

Levels: new → learning → practising → proficient → mastered. "mastered" needs understanding,
recall and application ≥ 0.8, passes on at least two *different* applied items (application,
debugging or problem solving), and retention ≥ 0.7. Syntax recall alone never reaches it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

Skill = Literal[
    "understanding", "recall", "application", "debugging", "problem_solving", "retention"
]
SKILLS: tuple[Skill, ...] = (
    "understanding",
    "recall",
    "application",
    "debugging",
    "problem_solving",
    "retention",
)
ACTIVITY_SKILL: dict[str, Skill] = {
    "concept_check": "understanding",
    "predict_output": "understanding",
    "concept_compare": "understanding",
    "teach_back": "understanding",
    "flashcard": "recall",
    "reverse_card": "recall",
    "fill_missing": "recall",
    "write_from_memory": "recall",
    "code_completion": "recall",
    "learn_by_doing": "application",
    "build": "application",
    "speed": "application",
    "fix_bug": "debugging",
    "code_detective": "debugging",
    "incident": "debugging",
    "challenge": "problem_solving",
    "system_design": "problem_solving",
    "reverse_engineering": "problem_solving",
    "mock_interview": "problem_solving",
}
APPLIED: frozenset[Skill] = frozenset({"application", "debugging", "problem_solving"})
REVIEW_ACTIVITIES = frozenset({"flashcard", "reverse_card"})
# activities where code is written (coding accuracy counts only these)
CODING = frozenset(
    {a for a, sk in ACTIVITY_SKILL.items() if sk in APPLIED}
    | {"fill_missing", "write_from_memory", "code_completion"}
)
VERIFIER_WEIGHT = {"tests": 1.0, "exact": 1.0, "ai": 0.8, "self": 0.5}
MODE_FACTOR = {"mentor": 0.7, "practice": 1.0, "exam": 1.0}
HALF_LIFE_DAYS = 60.0
RETENTION_GAP = timedelta(days=3)
WINDOW = timedelta(days=90)

Level = Literal["new", "learning", "practising", "proficient", "mastered"]
LEVELS: tuple[Level, ...] = ("new", "learning", "practising", "proficient", "mastered")


@dataclass(frozen=True, slots=True)
class Ev:
    """The fields of one evidence row that the computation reads."""

    id: str
    concept: str
    pack: str
    item_id: str
    activity: str
    mode: str
    outcome: str
    score: float
    attempt: int
    hints_used: int
    solution_shown: bool
    verified_by: str
    created_at: datetime


def credit(e: Ev) -> float:
    if e.solution_shown:
        return 0.0
    hint = max(0.3, 1.0 - 0.2 * e.hints_used)
    return round(max(0.0, min(1.0, e.score)) * hint * MODE_FACTOR.get(e.mode, 1.0), 4)


def weight(e: Ev, now: datetime) -> float:
    age = max(0.0, (now - e.created_at).total_seconds() / 86400)
    return float(VERIFIER_WEIGHT.get(e.verified_by, 0.5) * 0.5 ** (age / HALF_LIFE_DAYS))


def why(e: Ev) -> str:
    """One line on how this row counted, for "why did my score change"."""
    parts = [f"{e.activity.replace('_', ' ')} ({e.mode})", e.outcome, f"score {e.score:.2f}"]
    if e.solution_shown:
        parts.append("solution shown, no credit")
    elif e.hints_used:
        parts.append(f"{e.hints_used} hint{'s' if e.hints_used != 1 else ''} used")
    if e.mode == "mentor":
        parts.append("guided (counts 70%)")
    if e.verified_by == "self":
        parts.append("self-graded (half weight)")
    elif e.verified_by == "ai":
        parts.append("AI-graded")
    return ", ".join(parts)


@dataclass(slots=True)
class SkillScore:
    value: float | None
    n: int

    def as_dict(self) -> dict[str, float | int | None]:
        return {"value": self.value, "n": self.n}


def _mean(rows: Sequence[Ev], now: datetime) -> SkillScore:
    tw = sum(weight(e, now) for e in rows)
    if not rows or tw <= 0:
        return SkillScore(None, len(rows))
    return SkillScore(round(sum(weight(e, now) * credit(e) for e in rows) / tw, 4), len(rows))


def retention_rows(rows: Sequence[Ev]) -> list[Ev]:
    """Rows that test long-term memory: recall/applied work ≥ RETENTION_GAP after the first pass."""
    first_pass: datetime | None = None
    out: list[Ev] = []
    for e in sorted(rows, key=lambda r: r.created_at):
        skill = ACTIVITY_SKILL.get(e.activity)
        if first_pass is not None and skill in APPLIED | {"recall"}:
            if e.created_at - first_pass >= RETENTION_GAP:
                out.append(e)
        if first_pass is None and e.outcome == "pass" and not e.solution_shown:
            first_pass = e.created_at
    return out


@dataclass(slots=True)
class ConceptState:
    concept: str
    pack: str
    skills: dict[Skill, SkillScore]
    level: Level
    missing: list[str] = field(default_factory=list)
    evidence: int = 0
    last_at: datetime | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "concept": self.concept,
            "pack": self.pack,
            "level": self.level,
            "skills": {k: v.as_dict() for k, v in self.skills.items()},
            "missing": self.missing,
            "evidence": self.evidence,
            "last_at": self.last_at,
        }


def _ok(s: SkillScore, at: float) -> bool:
    return s.value is not None and s.value >= at


def concept_state(concept: str, rows: Sequence[Ev], now: datetime) -> ConceptState:
    """Per-skill scores, the level, and what is still missing for the next level."""
    rows = [e for e in rows if e.concept == concept and e.created_at <= now]
    pack = concept.split(".", 1)[0]
    by: dict[Skill, list[Ev]] = {k: [] for k in SKILLS}
    for e in rows:
        sk = ACTIVITY_SKILL.get(e.activity)
        if sk:
            by[sk].append(e)
    by["retention"] = retention_rows(rows)
    sc = {k: _mean(v, now) for k, v in by.items()}
    applied_items = {
        e.item_id
        for e in rows
        if ACTIVITY_SKILL.get(e.activity) in APPLIED and e.outcome == "pass" and credit(e) > 0
    }
    best_applied = max((sc[k].value or 0.0) for k in APPLIED)
    apply = SkillScore(
        best_applied if any(sc[k].n for k in APPLIED) else None, sum(sc[k].n for k in APPLIED)
    )

    missing: list[str] = []
    if not rows:
        level: Level = "new"
        missing.append("No practice recorded yet")
    else:
        level = "learning"
        if _ok(sc["understanding"], 0.6) and _ok(sc["recall"], 0.6):
            level = "practising"
            if _ok(apply, 0.7) and applied_items:
                level = "proficient"
        if not _ok(sc["understanding"], 0.8):
            missing.append("Understanding below 80% (concept checks, predict the output)")
        if not _ok(sc["recall"], 0.8):
            missing.append("Syntax recall below 80% (flashcards, write from memory)")
        if not _ok(apply, 0.8):
            missing.append("Applying it below 80% (build, fix a bug, a challenge)")
        if len(applied_items) < 2:
            missing.append("Needs a correct solution to two different problems, not just one")
        if not _ok(sc["retention"], 0.7):
            missing.append(
                f"Needs a correct recall at least {RETENTION_GAP.days} days after first learning it"
            )
        if level == "proficient" and not missing:
            level = "mastered"
    return ConceptState(
        concept=concept,
        pack=pack,
        skills=sc,
        level=level,
        missing=missing,
        evidence=len(rows),
        last_at=max((e.created_at for e in rows), default=None),
    )


@dataclass(slots=True)
class Indicator:
    key: str
    value: float | None
    n: int
    basis: str

    def as_dict(self) -> dict[str, object]:
        return {"key": self.key, "value": self.value, "n": self.n, "basis": self.basis}


def _rate(rows: Iterable[Ev]) -> tuple[float | None, int]:
    rs = list(rows)
    if not rs:
        return None, 0
    return round(sum(1 for e in rs if e.outcome == "pass") / len(rs), 4), len(rs)


def indicators(rows: Sequence[Ev], now: datetime) -> list[Indicator]:
    """The dashboard gauges, each with how many evidence rows it rests on and what it measures."""
    rows = [e for e in rows if now - WINDOW <= e.created_at <= now]
    by: dict[Skill, list[Ev]] = {k: [] for k in SKILLS}
    concepts: dict[str, list[Ev]] = {}
    for e in rows:
        sk = ACTIVITY_SKILL.get(e.activity)
        if sk:
            by[sk].append(e)
        concepts.setdefault(e.concept, []).append(e)
    retention: list[Ev] = [x for v in concepts.values() for x in retention_rows(v)]

    out = [
        Indicator(
            "understanding",
            *_pair(_mean(by["understanding"], now)),
            "Concept checks, predict-the-output and teach-back, weighted by recency",
        ),
        Indicator(
            "syntax_retention",
            *_pair(_mean(by["recall"], now)),
            "Flashcards, fill-in and write-from-memory answers",
        ),
        Indicator(
            "memory_strength",
            *_pair(_mean(retention, now)),
            f"Recall at least {RETENTION_GAP.days} days after first learning a concept",
        ),
    ]
    first = [
        e
        for e in rows
        if e.activity in CODING
        and e.verified_by == "tests"
        and e.attempt == 1
        and e.mode != "mentor"
    ]
    out.append(Indicator("coding_accuracy", *_rate(first), "First attempts that passed every test"))
    out.append(
        Indicator(
            "problem_solving",
            *_pair(_mean(by["problem_solving"], now)),
            "Real-world challenges, system design and mock interviews",
        )
    )
    out.append(
        Indicator(
            "debugging",
            *_pair(_mean(by["debugging"], now)),
            "Fix-the-bug, code detective and incident exercises",
        )
    )
    exam = [e for e in rows if e.mode == "exam" and e.created_at >= now - timedelta(days=30)]
    out.append(
        Indicator(
            "exam_readiness",
            *_pair(_mean(exam, now)),
            "Exam-mode answers in the last 30 days (no help)",
        )
    )
    states = [concept_state(c, v, now) for c, v in concepts.items()]
    touched = len(states)
    mastered = sum(1 for s in states if s.level == "mastered")
    out.append(
        Indicator(
            "mastery",
            round(mastered / touched, 4) if touched else None,
            touched,
            "Concepts mastered of the concepts practised",
        )
    )
    this_week = [e for e in rows if e.created_at > now - timedelta(days=7)]
    last_week = [
        e for e in rows if now - timedelta(days=14) < e.created_at <= now - timedelta(days=7)
    ]
    a, b = _mean(this_week, now), _mean(last_week, now)
    delta = (
        round(a.value - b.value, 4)
        if a.value is not None and b.value is not None and a.n >= 3 and b.n >= 3
        else None
    )
    out.append(
        Indicator(
            "weekly_improvement",
            delta,
            a.n + b.n,
            "Average credit this week minus last week (needs 3+ answers in each)",
        )
    )
    reviews = [
        e
        for e in rows
        if e.activity in REVIEW_ACTIVITIES and e.created_at >= now - timedelta(days=30)
    ]
    out.append(
        Indicator(
            "revision_performance", *_rate(reviews), "Memory Lab reviews remembered, last 30 days"
        )
    )
    return out


def _pair(s: SkillScore) -> tuple[float | None, int]:
    return s.value, s.n


def pack_summary(rows: Sequence[Ev], now: datetime) -> dict[str, dict[str, int]]:
    """Per language pack: how many concepts are at each level (only practised ones)."""
    concepts: dict[str, list[Ev]] = {}
    for e in rows:
        concepts.setdefault(e.concept, []).append(e)
    out: dict[str, dict[str, int]] = {}
    for c, v in concepts.items():
        st = concept_state(c, v, now)
        p = out.setdefault(st.pack, {lv: 0 for lv in LEVELS if lv != "new"})
        p[st.level] = p.get(st.level, 0) + 1
    return out
