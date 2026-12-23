"""The bundled exercise catalogue: free-exercise-db metadata, data only (docs/49-fitness.md).

`cat:<id>` refs are checked against it; muscle statistics, substitution candidates and the
Fitness Agent's context are built from it. Images and instructions are not vendored
(app/fitness/data/LICENSE.md).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "exercises.json"
SOURCE_COMMIT = "a304abf2afcf2d2e89db658431f2a1ae52b5ebf1"

MUSCLES: tuple[str, ...] = (
    "abdominals", "abductors", "adductors", "biceps", "calves", "chest", "forearms", "glutes",
    "hamstrings", "lats", "lower back", "middle back", "neck", "quadriceps", "shoulders",
    "traps", "triceps",
)  # fmt: skip
EQUIPMENT: tuple[str, ...] = (
    "bands", "barbell", "body only", "cable", "dumbbell", "e-z curl bar", "exercise ball",
    "foam roll", "kettlebells", "machine", "medicine ball", "other",
)  # fmt: skip
CATALOGUE_CATEGORIES: tuple[str, ...] = (
    "cardio", "olympic weightlifting", "plyometrics", "powerlifting", "strength", "stretching",
    "strongman",
)  # fmt: skip
LEVELS: tuple[str, ...] = ("beginner", "intermediate", "expert")

CAT = "cat:"
CUSTOM = "custom:"


@dataclass(frozen=True, slots=True)
class CatalogueExercise:
    id: str
    name: str
    category: str
    level: str
    equipment: str
    force: str | None
    mechanic: str | None
    primary_muscles: tuple[str, ...]
    secondary_muscles: tuple[str, ...]

    @property
    def ref(self) -> str:
        return CAT + self.id


@dataclass(frozen=True, slots=True)
class Catalogue:
    meta: dict[str, object]
    by_id: dict[str, CatalogueExercise]

    def get(self, ref: str) -> CatalogueExercise | None:
        """The entry for a `cat:<id>` ref (None for anything else)."""
        if not ref.startswith(CAT):
            return None
        return self.by_id.get(ref[len(CAT) :])

    def __len__(self) -> int:
        return len(self.by_id)


@cache
def catalogue() -> Catalogue:
    raw = json.loads(DATA.read_text(encoding="utf-8"))
    by_id = {
        e["id"]: CatalogueExercise(
            id=e["id"],
            name=e["name"],
            category=e["category"],
            level=e["level"],
            equipment=e["equipment"],
            force=e["force"],
            mechanic=e["mechanic"],
            primary_muscles=tuple(e["primaryMuscles"]),
            secondary_muscles=tuple(e["secondaryMuscles"]),
        )
        for e in raw["items"]
    }
    return Catalogue(meta=dict(raw["meta"]), by_id=by_id)


def ref_kind(ref: str) -> str | None:
    """ "cat" / "custom" for a well-formed ref, else None (the id part is checked elsewhere)."""
    if ref.startswith(CAT) and len(ref) > len(CAT):
        return "cat"
    if ref.startswith(CUSTOM) and len(ref) > len(CUSTOM):
        return "custom"
    return None


LEVEL_RANK = {lvl: i for i, lvl in enumerate(LEVELS)}


def substitution_candidates(
    source_primary: tuple[str, ...] | list[str],
    *,
    exclude_ref: str,
    equipment: list[str] | tuple[str, ...],
    mechanic: str | None = None,
    force: str | None = None,
    limit: int = 12,
) -> list[CatalogueExercise]:
    """Deterministic alternatives: catalogue strength-type exercises sharing a primary muscle,
    using only the given equipment (none given = any), scored by muscle overlap, then the
    same mechanic and force, then name. The Fitness Agent may only rank these."""
    primary = set(source_primary)
    if not primary:
        return []
    allowed = set(equipment)
    scored: list[tuple[int, str, CatalogueExercise]] = []
    for e in catalogue().by_id.values():
        if e.ref == exclude_ref or e.category == "stretching":
            continue
        if allowed and e.equipment not in allowed:
            continue
        overlap = len(primary & set(e.primary_muscles))
        if not overlap:
            continue
        score = overlap * 4 + (2 if mechanic and e.mechanic == mechanic else 0)
        score += 1 if force and e.force == force else 0
        scored.append((-score, e.name, e))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [e for _, _, e in scored[:limit]]


__all__ = [
    "CAT",
    "CATALOGUE_CATEGORIES",
    "CUSTOM",
    "EQUIPMENT",
    "LEVELS",
    "LEVEL_RANK",
    "MUSCLES",
    "SOURCE_COMMIT",
    "Catalogue",
    "CatalogueExercise",
    "catalogue",
    "ref_kind",
    "substitution_candidates",
]
