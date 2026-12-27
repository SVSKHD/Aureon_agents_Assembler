"""Writes ../interfaces.json: every operation, service method and session command of the editor.

python tests/fixtures/studio_phase2/make/names.py EDITOR_CHECKOUT
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def methods(text: str, name: str) -> list[str]:
    found = re.search(rf"export interface {name} \{{(.*?)\n?\}}\n", text, re.S)
    assert found, name
    return re.findall(r"(?:^|\{|;|\n)\s*(\w+)\((?:\w+[?]?:|\))", found[1] + "\n")


def main() -> None:
    src = Path(sys.argv[1]) / "src" / "lib"
    services = (src / "gateway" / "services.ts").read_text()
    claude = (src / "gateway" / "claude.ts").read_text()
    calendar = (src / "calendar-sync.ts").read_text()
    backend = re.search(r"export interface Backend \{(.*?)\n\}", services, re.S)
    assert backend
    out = {
        "patches": list(
            dict.fromkeys(
                re.findall(
                    r"\| \{ op: '(\w+)'", (src / "patch.ts").read_text().split("PatchScope")[0]
                )
            )
        ),
        "services": {
            key: methods(services + claude + calendar, kind)
            for key, kind in re.findall(r"(\w+): (\w+)", backend[1])
        },
        "commands": re.findall(
            r"\{ type: '(\w+)'", claude.split("SessionCommand =")[1].split("\n")[0]
        ),
        "events": re.findall(
            r"\| \{ type: '(\w+)'", claude.split("GatewayEvent =")[1].split("SessionCommand")[0]
        ),
    }
    (Path(__file__).parents[1] / "interfaces.json").write_text(json.dumps(out, indent=1) + "\n")


if __name__ == "__main__":
    main()
