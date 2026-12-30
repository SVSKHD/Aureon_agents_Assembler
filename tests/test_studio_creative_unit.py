"""The isolated creative runner and its spool, without Claude and without a database."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any

import pytest

from app.studio.creative import _parts_context, activity_of
from app.studio.settings import StudioSettings
from app.studio.spool import Spool
from app.workers import studio_creative
from app.workers.studio_creative import Runner, Stream
from tests.creative_stub import seen, stub
from tests.studio_helpers import timeline_v4

RUN = "a" * 32
ENV = {"PATH": "/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": "login", "DATABASE_URL": "secret"}


def submit(spool: Spool, run: str = RUN, **request: Any) -> None:
    new = spool.prepare(run)
    body = {"model": "opus", "max_turns": 7, "max_seconds": 30, "max_usd": "1.50",
            "max_bytes": 1_000_000, "prompt": "make it", **request}  # fmt: skip
    (new / "request.json").write_text(json.dumps(body))
    assert spool.submit(run)


def test_every_limit_reaches_claude_and_no_secret_does(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    submit(spool)
    r = Runner(spool, ENV, stub(tmp_path / "bin", "(out / 'a.txt').write_text('x')"))
    assert r.once() and not r.once()
    s = seen(tmp_path / "bin")
    a = s["argv"]
    want = {"--model": "opus", "--max-turns": "7", "--max-budget-usd": "1.50",
            "--output-format": "stream-json", "--permission-mode": "dontAsk"}  # fmt: skip
    for flag, value in want.items():
        assert a[a.index(flag) + 1] == value
    assert "--strict-mcp-config" in a and "--mcp-config" not in a
    assert "bypassPermissions" not in a and "--dangerously-skip-permissions" not in a
    assert s["prompt"] == "make it" and "make it" not in a
    assert set(s["env"]) - {"LC_CTYPE"} == {
        "PATH", "HOME", "TMPDIR", "LANG", "DISABLE_AUTOUPDATER", "CLAUDE_CODE_OAUTH_TOKEN"
    }  # fmt: skip
    assert not Path(s["env"]["HOME"]).exists()  # a home of its own, gone afterwards
    end = spool.state(RUN)
    assert end is not None and (end["state"], end["exit"], end["reason"]) == ("ended", 0, None)
    assert json.loads(end["stdout"])["total_cost_usd"] == 0.42


@pytest.mark.parametrize(
    ("body", "limits", "reason"),
    [
        ("time.sleep(60)", {"max_seconds": 1}, "timeout"),
        ("(out / 'big').write_bytes(b'x' * 5_000_000)", {}, None),  # EFBIG: the write fails
    ],
)
def test_a_run_ends_at_its_limits(
    tmp_path: Path, body: str, limits: dict[str, int], reason: str | None
) -> None:
    spool = Spool(tmp_path / "creative")
    submit(spool, **limits)
    began = time.monotonic()
    assert Runner(spool, ENV, stub(tmp_path / "bin", body)).once()
    assert time.monotonic() - began < 15
    end = spool.state(RUN)
    assert end is not None and end["reason"] == reason and end["exit"] != 0
    big = spool.job(RUN) / "work" / "out" / "big"
    assert not big.exists() or big.stat().st_size <= 1_000_000


def test_a_running_job_reports_counts_and_no_content(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    submit(spool, max_seconds=5)
    body = "turn(1, 'Bash'); turn(1, 'Write', out=9); turn(2, 'mcp__x__y'); time.sleep(60)"
    assert Runner(spool, ENV, stub(tmp_path / "bin", body)).once()
    end, noted = spool.state(RUN), spool.activity(RUN)
    assert end is not None and noted is not None
    # Two events of one message are one turn, and its last count is the right one.
    want = {"turns": 2, "tools": 3, "last_tool": "other", "input_tokens": 300, "output_tokens": 14}
    assert activity_of(end["activity"]) == activity_of(noted) == want
    assert (end["reason"], end["stdout"]) == ("timeout", "")
    assert "secret" not in json.dumps([end, noted])


@pytest.mark.parametrize("ends", [True, False])
def test_a_refused_login_ends_the_job_early(tmp_path: Path, ends: bool) -> None:
    """With an API key the CLI repeats a refused request for minutes; with a token it gives up."""
    spool = Spool(tmp_path / "creative")
    submit(spool)
    retry = {"type": "system", "subtype": "api_retry", "error": "authentication_failed"}
    body = f"for _ in range(2): print({json.dumps(json.dumps(retry))}, flush=True)\n"
    body += "sys.exit(1)" if ends else "time.sleep(60)"
    began = time.monotonic()
    assert Runner(spool, ENV, stub(tmp_path / "bin", body)).once()
    end = spool.state(RUN)
    assert end is not None and end["reason"] == "login_refused"
    assert time.monotonic() - began < 15


def test_the_event_stream_is_read_in_any_pieces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(studio_creative, "LINE_CAP", 50)
    f = io.BytesIO()
    s = Stream(f)
    line = b'{"type":"assistant","message":{"id":"a","usage":{"output_tokens":3}}}\n'
    data = b"not json\n[1]\n" + line[:40]
    for piece in (data, line[40:], b"x" * 80, b"y\n", b'{"type":"result","n":1}'):
        f.seek(0, 2)
        f.write(piece)
        s.poll()
    s.close()
    assert s.activity()["output_tokens"] == 3
    assert json.loads(s.result) == {"type": "result", "n": 1}


@pytest.mark.parametrize("raw", [None, [], {"turns": "9", "tools": -1, "last_tool": {}}])
def test_a_forged_activity_is_harmless(raw: Any) -> None:
    seen = activity_of(raw)
    assert seen is None or (seen["turns"], seen["tools"], seen["last_tool"]) == (0, 0, None)


def test_the_runner_shows_that_it_lives(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    spool.root.mkdir()
    r = Runner(spool, ENV, stub(tmp_path / "bin"))
    assert spool.runner() is None
    r.alive()
    st = spool.runner()
    assert st is not None and st["mcp"] == []
    assert st is not None and (st["version"], st["busy"]) == ("2.1.355", False)
    (spool.root / "runner.json").unlink()
    (spool.root / "runner.json").symlink_to("/etc/hostname")
    assert spool.runner() is None  # a link is not followed
    assert Runner(spool, ENV, "/does/not/exist").version == ""


def test_a_cancelled_run_is_killed(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    submit(spool)
    spool.cancel(RUN)
    assert Runner(spool, ENV, stub(tmp_path / "bin", "time.sleep(60)")).once()
    end = spool.state(RUN)
    assert end is not None and end["reason"] == "cancelled"


def test_a_run_is_started_once_or_withdrawn(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    submit(spool)
    assert spool.withdraw(RUN)
    assert not spool.start(RUN) and spool.waiting() == []
    other = "b" * 32
    submit(spool, other)
    assert spool.start(other)
    assert not spool.withdraw(other)
    # The runner's container restarted: the job is reported, not run again.
    r = Runner(spool, ENV, "/does/not/exist")
    r.recover()
    st = spool.state(other)
    assert st is not None and st["reason"] == "runner_restarted"
    assert not r.once()


def test_a_job_cannot_queue_another(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    submit(spool)
    forged = (
        "j = pathlib.Path('../../' + 'c' * 32); j.mkdir(); "
        "(j / 'request.json').write_text(json.dumps(dict(model='opus', max_turns=9999)))"
    )
    r = Runner(spool, ENV, stub(tmp_path / "bin", forged))
    assert r.once() and not r.once()
    assert [p.name for p in spool.jobs.iterdir()] == [RUN]


def test_a_broken_request_is_an_error_not_a_crash(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "creative")
    new = spool.prepare(RUN)
    (new / "request.json").write_text("{}")
    spool.submit(RUN)
    assert Runner(spool, ENV, "claude").once()
    st = spool.state(RUN)
    assert st is not None and st["reason"] == "runner_error"


def test_a_part_gets_only_its_own_clips() -> None:
    t = timeline_v4(clips=0)
    t["scenes"] = [{"id": f"s{i}", "duration": 60} for i in range(5)]
    t["clips"] = [
        {"id": f"c{i}", "sceneId": f"s{i}", "trackId": "t1", "track": "image", "start": 0,
         "duration": 30, "assetId": f"a{i}"}
        for i in range(5)
    ]  # fmt: skip

    class Rev:
        timeline = t

    context, assets = _parts_context(Rev(), {"scene:s0": "k"})  # type: ignore[arg-type]
    assert [c["id"] for c in context["clips"]] == ["c0", "c1"]  # its own, and the next scene's
    assert assets == {"a0", "a1"}
    assert context["parts"] == [{"id": "scene:s0", "frames": 60}]


def test_off_and_free_of_charge_by_default() -> None:
    s = StudioSettings(_env_file=None)
    assert not s.STUDIO_CREATIVE_ENABLED
    assert s.STUDIO_CREATIVE_BRAND_BUDGET_USD == s.STUDIO_CREATIVE_TOTAL_BUDGET_USD == 0
    assert s.STUDIO_TEXT_BUDGET_USD == 0
    with pytest.raises(ValueError):
        StudioSettings(_env_file=None, STUDIO_CREATIVE_MODELS=["--dangerous"])
