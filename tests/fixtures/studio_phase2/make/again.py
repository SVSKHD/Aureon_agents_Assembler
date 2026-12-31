"""Asks a newer editor for its answers to the patches of golden.json, and writes those that changed.

    PYTHONPATH=. python tests/fixtures/studio_phase2/make/again.py EDITOR_CHECKOUT

Prints what the changed ones have in common; look at each before committing it.
"""

from __future__ import annotations

import collections
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import cases

OUT = Path(__file__).parent.parent


def digest(x: Any) -> str:
    raw = json.dumps(x, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def main() -> None:
    golden = json.loads((OUT / "golden.json").read_text())
    data = json.loads((OUT / "projects.json").read_text())
    known = cases.variants(data["projects"])
    rows = golden["patches"]
    asked = json.dumps({"projects": known, "assets": data["assets"], "rows": rows})
    script = Path(__file__).with_name("patches.mjs")
    said = subprocess.run(
        ["node", str(script)], cwd=sys.argv[1], input=asked, stdout=subprocess.PIPE, check=True,
        text=True,
    ).stdout  # fmt: skip
    seen: collections.Counter[str] = collections.Counter()
    for row, got in zip(rows, json.loads(said), strict=True):
        new = {k: row[k] for k in ("project", "patches", "scope")}
        if "error" in got:
            new["error"] = got["error"]
        else:
            new |= {
                "result": digest(cases.normal(known[row["project"]], got["ok"])),
                "modified": len(got["modified"]), "sound": got["sound"],
                "scenes": [s["id"] in got["modified"] for s in got["ok"]["scenes"]],
            }  # fmt: skip
        if new != row:
            seen[" + ".join(x["op"] for x in row["patches"])] += 1
            print(row["project"], [k for k in new.keys() | row.keys() if new.get(k) != row.get(k)])
            row.clear()
            row.update(new)
    print(sum(seen.values()), "of", len(rows), "changed:", dict(seen))
    text = json.dumps(golden, ensure_ascii=False, separators=(",", ":"))
    (OUT / "golden.json").write_text(text + "\n")


if __name__ == "__main__":
    main()
