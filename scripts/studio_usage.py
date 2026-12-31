#!/usr/bin/env python3
"""Tokens of a Claude Code session, for a Studio task (docs/59-studio-context.md).

As a hook of Claude Code (`Stop` and `SessionEnd`), which gets the session's record on standard
input as {"transcript_path": ...}:

    python scripts/studio_usage.py --brand motiondozze --project <id> --task <id>

Adds up what Anthropic's API reported for every answer since the task was begun or continued
(--since), each answer once. Reads numbers only: no text of the conversation is kept or sent. It
prints them, and with --send reports them to the task.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

FIELDS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_input_tokens": "cache_read_tokens",
    "cache_creation_input_tokens": "cache_write_tokens",
}


def add_up(lines: Any, since: datetime | None = None) -> dict[str, int]:
    """One answer stands in several lines while it grows; the last one has its final numbers."""
    answers: dict[str, dict[str, int]] = {}
    if since is not None:
        since = since.astimezone()  # without a time zone it means the clock of this computer
    for line in lines:
        try:
            row = json.loads(line)
            said, mid = row["message"]["usage"], row["message"]["id"]
            at = datetime.fromisoformat(row["timestamp"])
        except (ValueError, KeyError, TypeError):
            continue
        if since is None or at >= since:
            answers[mid] = {to: int(said.get(k) or 0) for k, to in FIELDS.items()}
    total = dict.fromkeys(FIELDS.values(), 0)
    for one in answers.values():
        for k, v in one.items():
            total[k] += v
    return total if answers else {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--record", help="the session's record; otherwise named on standard input")
    parser.add_argument("--since", type=datetime.fromisoformat)
    parser.add_argument("--brand")
    parser.add_argument("--project")
    parser.add_argument("--task")
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args(argv)
    path = args.record or json.load(sys.stdin).get("transcript_path")
    if not path:
        print("studio-usage: no record", file=sys.stderr)
        return 1
    with Path(path).open(encoding="utf-8", errors="replace") as f:
        total = add_up(f, args.since)
    print(json.dumps(total))
    if args.send and total:
        if not (args.brand and args.project and args.task):
            parser.error("--send needs --brand, --project and --task")
        import studio_mcp as mcp

        s = mcp.Server(mcp.load(mcp.session_file()), ["edit"], brand=args.brand)
        call = {
            "name": "report_task",
            "arguments": {
                "brand": args.brand, "project_id": args.project, "task_id": args.task,
                "usage": total,
            },
        }  # fmt: skip
        answer = asyncio.run(
            s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
        )
        if not answer or answer.get("result", {}).get("isError", True):
            print("studio-usage: the numbers were not taken", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
