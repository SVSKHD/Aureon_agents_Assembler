"""Writes the golden files next to this folder, from the unmodified Phase 2 editor.

Run by hand, only when the editor changes (see ../README.md); the tests need neither the editor
nor a browser. Every answer in golden.json comes from the editor's own code.

    PYTHONPATH=. python tests/fixtures/studio_phase2/make/make.py HARNESS_DIST SAMPLE_ZIP
"""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import json
import os
import random
import sys
import tempfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import cases

from app.studio.browser import Page

OUT = Path(__file__).parent.parent
STUDIO = Path(__file__).parents[4] / "app" / "studio"
BRANDS = ("motiondozze", "svskhd")  # Aquakart is not a Studio brand


@contextlib.contextmanager
def editor(dist: Path) -> Iterator[Any]:
    kinds = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}

    def answer(path: str) -> tuple[str, bytes] | None:
        f = dist / path
        return (
            (kinds.get(f.suffix, "application/octet-stream"), f.read_bytes())
            if f.is_file()
            else None
        )

    with (
        tempfile.TemporaryDirectory() as d,
        Page(os.environ["CHROME"], Path(d), answer, sandbox=False) as page,
    ):
        page.open("index.html", "window.ready===true")
        yield lambda name, *a: page.call(f"window.ref.{name}", *a)


def digest(x: Any) -> str:
    raw = json.dumps(x, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def write(name: str, data: Any) -> None:
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")


def main() -> None:
    dist, sample = map(Path, sys.argv[1:3])
    with editor(dist) as ask:
        data = ask("data")
        assets = [a for a in data["assets"] if a.get("brandId") in (*BRANDS, "shared", None)]
        projects = [p for p in data["projects"] if p["brandId"] in BRANDS]
        used = json.dumps(projects)
        assets = [a for a in assets if f'"{a["id"]}"' in used]
        keep = ("id", "kind", "brandId", "durationSec")
        write(
            "projects.json",
            {
                "projects": projects,
                "assets": [{k: a[k] for k in keep if a.get(k) is not None} for a in assets],
            },
        )
        ask("setAssets", assets)
        known = cases.variants(projects)
        r = random.Random(19)
        patches = []
        for _ in range(500):
            name = r.choice(list(known))
            p = known[name]
            rows = [cases.one(p, r) for _ in range(r.choice([1, 1, 1, 2]))]
            scope = cases.scope(p, r)
            patch = {
                "projectId": p["id"], "baseRevision": p["revision"], "scope": scope,
                "patches": rows, "estimatedTokens": 0, "note": "",
            }  # fmt: skip
            got = ask("patchSet", p, patch)
            row: dict[str, Any] = {"project": name, "patches": rows, "scope": scope}
            if "ok" in got:
                changed = ask("impact", p, got["ok"])
                row |= {
                    "result": digest(cases.normal(p, got["ok"])),
                    "modified": len(changed["modified"]), "sound": changed["audioRemix"],
                    "scenes": [s["id"] in changed["modified"] for s in got["ok"]["scenes"]],
                }  # fmt: skip
            else:
                row["error"] = got["error"]
            patches.append(row)
        checks = []
        for name, p in known.items():
            for change in cases.CHANGES:
                q = copy.deepcopy(p)
                try:
                    cases.change(q, change)
                except (KeyError, IndexError):
                    continue
                got = ask("check", q, assets)
                checks.append({"project": name, "change": change, "error": got.get("error")})
        text = (OUT / "claude-project.json").read_text()
        manifests = []
        for change in cases.MANIFESTS:
            m = json.loads(text)
            cases.change(m, change)
            got = ask("manifest", json.dumps(m))
            manifests.append({"change": change, "error": got.get("error")})
        frames: dict[str, Any] = {"width": 108, "height": 192, "project": "demo-svskhd"}
        numbers = [4, 60, 150, 151, 300]
        p = known["demo-svskhd"]
        ask("frames", p, numbers, 108, 192)  # the first drawing of a glyph is not yet settled
        drawn = ask("frames", p, numbers, 108, 192)
        raw = b"".join(base64.b64decode(f) for f in drawn["frames"])
        (OUT / "frames.bin").write_bytes(zlib.compress(raw, 9))
        write(
            "golden.json",
            {
                "patches": patches, "checks": checks, "manifests": manifests,
                "expand": {k: digest(cases.plain(ask("expand", p)["clips"], {}))
                           for k, p in known.items()},
                "frames": {**frames, "numbers": numbers, "failed": drawn["failed"]},
            },
        )  # fmt: skip
        got = ask("sample", base64.b64encode(sample.read_bytes()).decode(), "motiondozze")
        keep = ("id", "name", "kind", "durationSec", "fps", "contentHash", "bytes")
        files = [{k: a.get(k) for k in keep} for a in got["assets"]]
        rest = {k: got[k] for k in ("project", "warnings", "files")}
        write("sample-project.json", {"assets": files, **rest})
        write("services.json", data["services"])
        # From the code: the files in docs/contracts lag behind it.
        write("../../../docs/studio-phase2-mcp-tools.json", data["contracts"])
        for name, what in (
            ("effects-registry", "effects"),
            ("creative-project-v5.schema", "schema"),
        ):
            text = json.dumps(data[what], ensure_ascii=False, indent=1)
            (STUDIO / f"{name}.json").write_text(text + "\n")


if __name__ == "__main__":
    main()
