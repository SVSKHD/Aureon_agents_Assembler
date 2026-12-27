"""docs/58-studio-phase2.md against the editor's interfaces and Studio's API: nothing of the editor
is missing from the map, and nothing in the map is made up."""

from __future__ import annotations

import json
import re
from pathlib import Path

from tests.test_studio_mcp import CONTRACT, mcp

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "studio_phase2"
TEXT = (ROOT / "docs" / "58-studio-phase2.md").read_text()
EDITOR = json.loads((FIXTURES / "interfaces.json").read_text())
ROUTES = {
    f"{method.upper()} {path.removeprefix(mcp.API)}"
    for path, methods in CONTRACT["paths"].items()
    for method in methods
}


def table(head: str) -> list[list[str]]:
    """The rows of the one table whose first column has this heading."""
    (found,) = re.findall(rf"^\| {head} \|.*\n\|[-|]+\n((?:\|.*\n)+)", TEXT, re.M)
    return [[c.strip() for c in row.strip("|").split("|")] for row in found.splitlines()]


def code(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


def test_every_patch_operation_is_mapped() -> None:
    assert [code(r[0])[0] for r in table("Patch")] == EDITOR["patches"]


def test_every_service_method_is_mapped_to_a_real_route() -> None:
    rows = table("Interface")
    want = {f"{s}.{m}" for s, methods in EDITOR["services"].items() for m in methods}
    names = [code(r[0])[0] for r in rows]
    assert set(names) == want and len(names) == len(want)
    assert {s["key"] for s in json.loads((FIXTURES / "services.json").read_text())} == set(
        EDITOR["services"]
    )
    assert all(r[2] in ("yes", "partly", "no") for r in rows)
    # Whatever does not fit completely says why.
    assert all(r[3] for r in rows if r[2] != "yes")


def test_every_command_and_event_is_mapped() -> None:
    assert {code(r[0])[0] for r in table("Command")} == set(EDITOR["commands"])
    assert {e for r in table("Event") for e in code(r[0])} == set(EDITOR["events"])


def test_every_route_in_the_text_exists() -> None:
    named = set(re.findall(r"`((?:GET|POST|PUT|PATCH|DELETE) /[^`]*)`", TEXT))
    assert named and named <= ROUTES, named - ROUTES
    short = set(re.findall(r"`((?:GET|POST|PUT) \.\.\./[^`\s]*)", TEXT))
    assert short
    for s in short:
        method, _, tail = s.partition(" ...")
        assert any(r.startswith(method) and r.endswith(tail) for r in ROUTES), s


def test_every_tool_is_in_the_text_as_it_is_offered() -> None:
    rows = {code(r[0])[0]: r[1] for r in table("Tool")}
    assert rows == dict.fromkeys(mcp.editor.TOOLS, "yes") | dict.fromkeys(
        mcp.editor.NOT_OFFERED, "no"
    )
    assert set(rows) == set(mcp.editor.contracts())
    assert f"{len(mcp.editor.TOOLS)} are offered and {len(mcp.editor.NOT_OFFERED)} are not" in TEXT
