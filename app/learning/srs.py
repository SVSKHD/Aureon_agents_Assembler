"""Spaced repetition for Memory Lab cards (docs/51-learning.md). Pure and deterministic.

A card climbs stages; stage k waits intervals[k-1] days * ease (the defaults are the person's
configured 1, 3, 7, 14, 30, 60 days). Stage 0 is a new card, due on the day it was made.

Grades come from the actual recall:
    again  forgot: back two stages, due tomorrow, ease -0.2, a lapse
    hard   remembered with effort: same stage, 80% of its interval, ease -0.05
    good   remembered: next stage
    easy   instantly: two stages up, 130% of the interval, ease +0.1
Ease stays within 0.7..1.5 and adapts each card to how it is really remembered.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

Grade = Literal["again", "hard", "good", "easy"]
DEFAULT_INTERVALS = (1, 3, 7, 14, 30, 60)
EASE_MIN, EASE_MAX = 0.7, 1.5


@dataclass(frozen=True, slots=True)
class CardState:
    stage: int
    ease: float
    interval_days: int
    due_on: date
    reps: int
    lapses: int


def _interval(intervals: tuple[int, ...] | list[int], stage: int) -> int:
    if stage <= 0:
        return 0
    return intervals[min(stage, len(intervals)) - 1]


def review(
    state: CardState,
    grade: Grade,
    on: date,
    intervals: tuple[int, ...] | list[int] = DEFAULT_INTERVALS,
) -> CardState:
    top = len(intervals)
    stage, ease, lapses = state.stage, state.ease, state.lapses
    if grade == "again":
        stage, ease, lapses = max(0, stage - 2), ease - 0.2, lapses + 1
        days = 1
    elif grade == "hard":
        ease -= 0.05
        days = max(1, round(max(1, _interval(intervals, max(1, stage))) * ease * 0.8))
    elif grade == "good":
        stage = min(top, stage + 1)
        days = max(1, round(_interval(intervals, stage) * ease))
    else:
        stage, ease = min(top, stage + 2), ease + 0.1
        days = max(1, round(_interval(intervals, stage) * ease * 1.3))
    ease = round(min(EASE_MAX, max(EASE_MIN, ease)), 2)
    return CardState(stage, ease, days, on + timedelta(days=days), state.reps + 1, lapses)


def recalled(grade: Grade) -> bool:
    return grade != "again"


def grade_score(grade: Grade) -> float:
    return {"again": 0.0, "hard": 0.6, "good": 1.0, "easy": 1.0}[grade]
