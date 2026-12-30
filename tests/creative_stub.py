"""A stand-in for the `claude` program: a script that does what a test wrote for it."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ENVELOPE = {
    "type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.42,
    "result": "done",
    "modelUsage": {"model-x": {"inputTokens": 10, "outputTokens": 20,
                               "cacheReadInputTokens": 3, "cacheCreationInputTokens": 4}},
}  # fmt: skip


def stub(where: Path, body: str = "", envelope: dict[str, Any] | None = None) -> str:
    """The path of an executable that notes how it was called, runs `body`, then answers."""
    where.mkdir(parents=True, exist_ok=True)
    path, seen = where / "claude", where / "seen.json"
    answer = json.dumps(ENVELOPE if envelope is None else envelope)
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys, time\n"
        "if sys.argv[1:] == ['--version']:\n    print('2.1.355 (Claude Code)'); sys.exit()\n"
        "def turn(n, *tools, out=5):\n"
        "    print(json.dumps(dict(type='assistant', message=dict(id=f'm{n}', usage=dict("
        "input_tokens=100, cache_read_input_tokens=50, output_tokens=out), content=["
        "dict(type='tool_use', name=t, input=dict(command='secret')) for t in tools]))), "
        "flush=True)\n"
        "prompt = sys.stdin.read()\n"
        "out = pathlib.Path('out')\n"
        f"pathlib.Path({str(seen)!r}).write_text(json.dumps(dict(argv=sys.argv[1:], "
        "env=dict(os.environ), prompt=prompt, cwd=os.getcwd(), "
        "files=sorted(str(p) for p in pathlib.Path('.').rglob('*')))))\n"
        f"{body}\n"
        f"print({answer!r})\n"
    )
    path.chmod(0o755)
    return str(path)


def seen(where: Path) -> dict[str, Any]:
    return dict(json.loads((where / "seen.json").read_text()))
