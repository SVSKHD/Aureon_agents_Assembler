"""Starter routines (POST /api/v1/fitness/routines/templates/{ppl|upper_lower}).

Fixed, deterministic templates built only from catalogue exercises (`cat:<id>`). The unit tests
check that every ref exists in the vendored catalogue. Loads are left empty: the person sets
their own; nothing is guessed for them.
"""

from __future__ import annotations

from typing import Any, Literal

TemplateName = Literal["ppl", "upper_lower"]

# (catalogue id, sets, reps_min, reps_max, rest seconds)
_Row = tuple[str, int, int, int, int]

_ROUTINES: dict[TemplateName, list[tuple[str, str, list[_Row]]]] = {
    "ppl": [
        (
            "Push",
            "push",
            [
                ("Barbell_Bench_Press_-_Medium_Grip", 4, 6, 10, 150),
                ("Standing_Military_Press", 3, 6, 10, 120),
                ("Incline_Dumbbell_Press", 3, 8, 12, 90),
                ("Side_Lateral_Raise", 3, 12, 15, 60),
                ("Triceps_Pushdown", 3, 10, 15, 60),
            ],
        ),
        (
            "Pull",
            "pull",
            [
                ("Barbell_Deadlift", 3, 5, 8, 180),
                ("Pullups", 3, 6, 10, 120),
                ("Bent_Over_Barbell_Row", 3, 8, 12, 90),
                ("Face_Pull", 3, 12, 15, 60),
                ("Barbell_Curl", 3, 8, 12, 60),
            ],
        ),
        (
            "Legs",
            "legs",
            [
                ("Barbell_Squat", 4, 6, 10, 180),
                ("Romanian_Deadlift", 3, 8, 12, 120),
                ("Leg_Press", 3, 10, 15, 90),
                ("Lying_Leg_Curls", 3, 10, 15, 60),
                ("Standing_Calf_Raises", 4, 10, 15, 60),
            ],
        ),
    ],
    "upper_lower": [
        (
            "Upper",
            "upper",
            [
                ("Barbell_Bench_Press_-_Medium_Grip", 4, 6, 10, 150),
                ("Bent_Over_Barbell_Row", 4, 6, 10, 120),
                ("Seated_Dumbbell_Press", 3, 8, 12, 90),
                ("Wide-Grip_Lat_Pulldown", 3, 8, 12, 90),
                ("Barbell_Curl", 2, 10, 12, 60),
                ("Triceps_Pushdown", 2, 10, 12, 60),
            ],
        ),
        (
            "Lower",
            "lower",
            [
                ("Barbell_Squat", 4, 6, 10, 180),
                ("Romanian_Deadlift", 3, 8, 10, 120),
                ("Leg_Press", 3, 10, 12, 90),
                ("Lying_Leg_Curls", 3, 10, 15, 60),
                ("Standing_Calf_Raises", 4, 10, 15, 60),
                ("Plank", 3, 1, 1, 60),
            ],
        ),
    ],
}


def template(name: TemplateName) -> list[dict[str, Any]]:
    """[{name, kind, items}] with routine items in the API's RoutineItem shape."""
    out: list[dict[str, Any]] = []
    for title, kind, rows in _ROUTINES[name]:
        items: list[dict[str, Any]] = [
            {
                "exercise_ref": f"cat:{cid}",
                "position": i,
                "group_key": None,
                "set_type": "normal",
                "sets": sets,
                "reps_min": lo,
                "reps_max": hi,
                "weight_kg": None,
                "duration_s": 30 if cid == "Plank" else None,
                "rest_s": rest,
                "drop_sets": [],
                "notes": "",
            }
            for i, (cid, sets, lo, hi, rest) in enumerate(rows)
        ]
        for item in items:  # a plank is held, not counted
            if item["duration_s"] is not None:
                item["reps_min"] = item["reps_max"] = None
        out.append({"name": title, "kind": kind, "items": items})
    return out


def all_refs() -> set[str]:
    return {f"cat:{row[0]}" for routines in _ROUTINES.values() for _, _, rows in routines
            for row in rows}  # fmt: skip


__all__ = ["TemplateName", "all_refs", "template"]
