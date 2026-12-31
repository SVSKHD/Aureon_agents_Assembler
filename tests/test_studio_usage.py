"""Tokens of a Claude Code session (scripts/studio_usage.py)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import studio_usage


def row(mid: str, hour: int, out: int) -> str:
    usage = {"input_tokens": 10, "output_tokens": out, "cache_read_input_tokens": 100}
    at = f"2027-01-01T{hour:02}:00:00.000Z"
    return json.dumps(
        {"timestamp": at, "message": {"id": mid, "usage": usage, "content": "secret"}}
    )


def test_every_answer_counts_once_and_only_since_the_task_began() -> None:
    lines = [row("a", 1, 5), row("b", 3, 1), row("b", 3, 7), "not json", '{"type": "user"}']
    total = studio_usage.add_up(lines, datetime(2027, 1, 1, 2, tzinfo=UTC))
    assert total == {
        "input_tokens": 10, "output_tokens": 7, "cache_read_tokens": 100, "cache_write_tokens": 0,
    }  # fmt: skip
    assert studio_usage.add_up(lines)["output_tokens"] == 12
    assert studio_usage.add_up([]) == {}  # nothing known, not zero


def test_only_numbers_are_printed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "s.jsonl"
    f.write_text(row("a", 1, 5))
    assert studio_usage.main(["--record", str(f)]) == 0
    assert "secret" not in capsys.readouterr().out
