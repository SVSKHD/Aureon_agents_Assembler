"""Build app/fitness/data/exercises.json from free-exercise-db (docs/49-fitness.md).

    python scripts/fitness_catalogue.py <free-exercise-db>/dist/exercises.json <commit>

Metadata only: id, name, category, level, equipment, force, mechanic, primaryMuscles,
secondaryMuscles. No instructions and no images: the photos have no clear licence and the
frontend serves the instruction text itself. The normalisation matches the frontend's
scripts/fitness-catalogue.mjs (a muscle listed as primary and secondary stays primary only,
names trimmed), so muscle statistics agree on both sides. Ids are unchanged.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "app" / "fitness" / "data" / "exercises.json"


def build(raw: list[dict[str, object]], commit: str) -> dict[str, object]:
    items = []
    for e in raw:
        primary = list(dict.fromkeys(e.get("primaryMuscles") or []))  # type: ignore[call-overload]
        secondary = [
            m
            for m in dict.fromkeys(e.get("secondaryMuscles") or [])  # type: ignore[call-overload]
            if m not in primary
        ]
        items.append(
            {
                "id": e["id"],
                "name": str(e["name"]).strip(),
                "category": e["category"],
                "level": e["level"],
                "equipment": e.get("equipment") or "other",
                "force": e.get("force") or None,
                "mechanic": e.get("mechanic") or None,
                "primaryMuscles": primary,
                "secondaryMuscles": secondary,
            }
        )
    items.sort(key=lambda x: str(x["id"]))
    meta = {
        "source": "https://github.com/yuhonas/free-exercise-db",
        "commit": commit,
        "license": "Unlicense (data only; images and instructions not included)",
        "count": len(items),
    }
    return {"meta": meta, "items": items}


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("usage: fitness_catalogue.py <exercises.json> <commit>")
    raw = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    data = build(raw, sys.argv[2])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    OUT.write_text(text + "\n", encoding="utf-8")
    print(f"{OUT}: {data['meta']['count']} exercises")  # type: ignore[index]


if __name__ == "__main__":
    main()
