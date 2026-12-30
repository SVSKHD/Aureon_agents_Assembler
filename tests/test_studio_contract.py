"""The Studio contract the ASTRA frontend builds on (docs/55-studio-frontend.md)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import export_studio_openapi as contract  # noqa: E402

HANDOFF = (ROOT / "docs" / "55-studio-frontend.md").read_text()


def test_the_published_contract_is_the_api() -> None:
    assert contract.OUT.read_text() == contract.render(), (
        "The Studio API changed. Run `python scripts/export_studio_openapi.py`, and tell the "
        "frontend what its diff shows."
    )


def test_every_route_names_its_permission() -> None:
    ops = [
        (method, path, op)
        for path, methods in contract.studio_schema()["paths"].items()
        for method, op in methods.items()
    ]
    assert len(ops) > 50
    known = {"view", "edit", "approve", "publish", "connect", "admin", "signed-in"}
    assert {op["x-permission"] for _, _, op in ops} == known
    for method, path, op in ops:
        if "{brand}" in path:
            assert op["x-permission"] != "signed-in", path
        # Reading needs "view" only, except administrators' pages and one's own unfinished upload.
        if method == "get" and op["x-permission"] not in ("view", "signed-in"):
            assert path.endswith(
                ("/grants", "/health", "/publishing/setup", "/uploads/{upload_id}")
            )
        csrf = any(p["name"] == "X-CSRF-Token" for p in op.get("parameters", []))
        assert csrf == (method != "get"), path


def test_the_handoff_names_only_error_codes_that_exist() -> None:
    table = HANDOFF.split("## Errors")[1].split("## Background jobs")[0]
    first = [line.split("|")[1] for line in table.splitlines() if line.startswith("| `")]
    named = set(re.findall(r"`([a-z_]+)`", " ".join(first)))
    code = "\n".join(
        p.read_text()
        for p in [*(ROOT / "app/studio").rglob("*.py"), *(ROOT / "app/api/v1").glob("studio*.py")]
    )
    assert len(named) > 15
    assert not {c for c in named if f'"{c}"' not in code}
