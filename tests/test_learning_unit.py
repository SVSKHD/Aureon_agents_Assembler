"""Learning Studio pure logic: mastery from evidence and spaced repetition (docs/51-learning.md)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from itertools import count

from app.learning import mastery as m
from app.learning import srs

NOW = datetime(2031, 5, 20, 12, 0, tzinfo=UTC)  # a fixed day, never today
_ids = count()


def ev(
    activity: str,
    *,
    days_ago: float = 0,
    outcome: str = "pass",
    score: float = 1.0,
    item: str = "i1",
    concept: str = "javascript.arrays.map",
    mode: str = "practice",
    hints: int = 0,
    shown: bool = False,
    by: str = "tests",
    attempt: int = 1,
) -> m.Ev:
    return m.Ev(
        id=str(next(_ids)),
        concept=concept,
        pack=concept.split(".")[0],
        item_id=item,
        activity=activity,
        mode=mode,
        outcome=outcome,
        score=score,
        attempt=attempt,
        hints_used=hints,
        solution_shown=shown,
        verified_by=by,
        created_at=NOW - timedelta(days=days_ago),
    )


def test_credit_rules():
    assert m.credit(ev("build")) == 1.0
    assert m.credit(ev("build", hints=2)) == 0.6
    assert m.credit(ev("build", hints=9)) == 0.3
    assert m.credit(ev("build", shown=True)) == 0.0
    assert m.credit(ev("build", mode="mentor")) == 0.7
    assert m.weight(ev("flashcard", by="self"), NOW) == 0.5
    assert abs(m.weight(ev("build", days_ago=60), NOW) - 0.5) < 1e-9


def test_no_evidence_is_new_and_shows_nothing():
    st = m.concept_state("javascript.arrays.map", [], NOW)
    assert st.level == "new"
    assert all(s.value is None and s.n == 0 for s in st.skills.values())
    assert all(i.value is None and i.n == 0 for i in m.indicators([], NOW))


def test_memorised_syntax_alone_is_never_mastered():
    rows = [ev("flashcard", days_ago=d) for d in (10, 6, 2)] + [
        ev("concept_check", days_ago=d) for d in (10, 5)
    ]
    st = m.concept_state("javascript.arrays.map", rows, NOW)
    assert st.skills["recall"].value == 1.0 and st.skills["understanding"].value == 1.0
    assert st.level == "practising"
    assert any("two different problems" in x for x in st.missing)


def test_one_problem_solved_twice_is_not_two_problems():
    rows = [
        ev("concept_check", days_ago=10),
        ev("flashcard", days_ago=10),
        ev("flashcard", days_ago=2),
        ev("build", days_ago=9, item="a"),
        ev("build", days_ago=1, item="a"),
    ]
    st = m.concept_state("javascript.arrays.map", rows, NOW)
    assert st.level == "proficient"
    assert any("two different problems" in x for x in st.missing)


def test_mastered_needs_application_on_new_problems_and_later_recall():
    rows = [
        ev("concept_check", days_ago=10),
        ev("predict_output", days_ago=9),
        ev("flashcard", days_ago=10),
        ev("build", days_ago=9, item="a"),
        ev("fix_bug", days_ago=2, item="b"),
        ev("write_from_memory", days_ago=1, item="c"),
    ]
    st = m.concept_state("javascript.arrays.map", rows, NOW)
    assert st.level == "mastered", st.missing
    assert st.skills["retention"].n == 2  # the fix_bug and the recall, days after the first pass


def test_retention_ignores_same_day_cramming():
    rows = [ev("flashcard", days_ago=0.1 * i) for i in range(5)]
    assert m.retention_rows(rows) == []


def test_revealed_solution_and_hints_lower_scores():
    clean = m.concept_state("javascript.arrays.map", [ev("build", item="a")], NOW)
    helped = m.concept_state("javascript.arrays.map", [ev("build", item="a", shown=True)], NOW)
    assert clean.skills["application"].value == 1.0
    assert helped.skills["application"].value == 0.0


def test_indicators_measure_real_rows():
    rows = [
        ev("build", attempt=1, item="a"),
        ev("build", attempt=1, outcome="fail", score=0, item="b"),
        ev("build", attempt=2, item="b"),
        ev("flashcard", by="self"),
        ev("reverse_card", outcome="fail", score=0, by="self"),
        ev("concept_check", mode="exam", by="exact", score=0.5, outcome="partial"),
    ]
    got = {i.key: i for i in m.indicators(rows, NOW)}
    assert got["coding_accuracy"].value == 0.5 and got["coding_accuracy"].n == 2
    assert got["revision_performance"].value == 0.5 and got["revision_performance"].n == 2
    assert got["exam_readiness"].value == 0.5 and got["exam_readiness"].n == 1
    assert got["weekly_improvement"].value is None  # no answers last week
    assert got["mastery"].value == 0.0 and got["mastery"].n == 1


def test_weekly_improvement_compares_two_full_weeks():
    rows = [ev("build", days_ago=9, score=0.5, outcome="partial", item=str(i)) for i in range(3)]
    rows += [ev("build", days_ago=2, item=str(i)) for i in range(3)]
    got = {i.key: i for i in m.indicators(rows, NOW)}
    assert got["weekly_improvement"].value is not None and got["weekly_improvement"].value > 0.45


def test_old_evidence_falls_out_of_the_window():
    got = {i.key: i for i in m.indicators([ev("build", days_ago=120)], NOW)}
    assert got["coding_accuracy"].n == 0


def test_pack_summary():
    rows = [ev("flashcard"), ev("flashcard", concept="python.loops.for")]
    assert m.pack_summary(rows, NOW) == {
        "javascript": {"learning": 1, "practising": 0, "proficient": 0, "mastered": 0},
        "python": {"learning": 1, "practising": 0, "proficient": 0, "mastered": 0},
    }


def test_every_activity_has_a_skill():
    from app.models.learning import ACTIVITIES

    assert set(ACTIVITIES) == set(m.ACTIVITY_SKILL)


DAY = date(2031, 5, 20)


def card(stage: int = 0, ease: float = 1.0) -> srs.CardState:
    return srs.CardState(stage, ease, 0, DAY, 0, 0)


def test_srs_follows_the_configured_intervals():
    c = card()
    seen = []
    for _ in range(7):
        c = srs.review(c, "good", DAY)
        seen.append(c.interval_days)
    assert seen == [1, 3, 7, 14, 30, 60, 60]


def test_srs_adapts_to_recall():
    forgot = srs.review(card(stage=4), "again", DAY)
    assert (forgot.stage, forgot.interval_days, forgot.lapses, forgot.ease) == (2, 1, 1, 0.8)
    assert forgot.due_on == DAY + timedelta(days=1)
    easy = srs.review(card(stage=1), "easy", DAY)
    assert easy.stage == 3 and easy.ease == 1.1 and easy.interval_days == round(7 * 1.1 * 1.3)
    hard = srs.review(card(stage=3), "hard", DAY)
    assert hard.stage == 3 and hard.interval_days == round(7 * 0.95 * 0.8)
    custom = srs.review(card(), "good", DAY, [2, 5])
    assert custom.interval_days == 2


def test_ease_is_bounded():
    c = card()
    for _ in range(10):
        c = srs.review(c, "again", DAY)
    assert c.ease == srs.EASE_MIN
    for _ in range(10):
        c = srs.review(c, "easy", DAY)
    assert c.ease == srs.EASE_MAX


# --- the mentor's prompt (app/learning/mentor.py) -------------------------------------------

from app.learning import mentor as mt  # noqa: E402


def test_exam_mode_never_builds_a_prompt():
    import pytest

    with pytest.raises(ValueError):
        mt.system_prompt("exam", "en", mt.Context(), mt.Known())


def test_practice_mode_forbids_full_solutions_and_carries_the_hint_level():
    p = mt.system_prompt("practice", "en", mt.Context(), mt.Known(), hint_level=7)
    assert "Never write the full solution" in p and "Hint level requested: 3." in p


def test_telugu_keeps_code_in_english_and_learner_facts_are_measured():
    k = mt.Known(
        level="practising", skills={"recall": 0.8, "debugging": None}, mistakes=["fix bug fail"]
    )
    p = mt.system_prompt("mentor", "te", mt.Context(code="x"), k)
    assert "Telugu" in p and "Keep code" in p
    assert "Level on this concept: practising." in p and "recall 80%" in p and "debugging" not in p
    assert "Recent mistakes on this concept: fix bug fail." in p
    assert "[[line:N]]" in p and "[[part:" not in p


def test_workspace_numbers_code_and_history_alternates():
    ctx = mt.Context(
        concept="javascript.arrays.map",
        code="a\nb",
        language="javascript",
        selected_lines="2",
        test_failures=["t1"],
        parts=["stack"],
    )
    msgs = mt.messages(
        [
            mt.Turn("assistant", "hi"),
            mt.Turn("user", "q1"),
            mt.Turn("user", "q1b"),
            mt.Turn("assistant", "a1"),
        ],
        "why?",
        ctx,
    )
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[0]["content"] == "q1\n\nq1b"
    last = msgs[-1]["content"]
    assert (
        "<workspace>" in last
        and "  1 a\n  2 b" in last
        and "Selected lines: 2" in last
        and "- t1" in last
    )
    assert last.endswith("why?")
    assert mt.messages([], "plain", mt.Context()) == [{"role": "user", "content": "plain"}]


def test_markers():
    assert mt.markers("see [[lines:3-5]] and [[part:call-stack]] [[bad:x]]") == [
        ("lines", "3-5"),
        ("part", "call-stack"),
    ]
