"""Motion graphics in their own container: the exchange folder from both sides."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from typing import Any

import pytest

from app.studio import engine, motion
from app.studio.browser import Stopped
from app.studio.engine import Engine
from app.studio.errors import StudioError
from app.studio.run import Cancelled
from app.workers.studio_motion import Runner
from tests.test_studio_engine import CHROME, needs_engine
from tests.test_studio_engine import PAGE as ENGINE
from tests.test_studio_motion import FFMPEG, PAGE

ASK = {"html": PAGE, "values": {}, "width": 240, "height": 320, "fps": 10, "frames": 5,
       "name": "not handed over"}  # fmt: skip


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("AUREON_HEARTBEAT_FILE", str(tmp_path / "beat"))
    monkeypatch.setattr(motion, "POLL_S", 0.01)
    (tmp_path / "motion").mkdir()
    files = SimpleNamespace(root=tmp_path, temp_dir=lambda: Path(mkdtemp(dir=tmp_path)))
    studio = SimpleNamespace(STUDIO_MOTION_ENABLED=True)
    return SimpleNamespace(files=files, studio=studio, stop=asyncio.Event())


@pytest.fixture
def runner(run: Any) -> Iterator[Runner]:
    yield from _running(run, Engine("engine-1:abc", {}))


def _running(run: Any, e: Engine) -> Iterator[Runner]:
    r, done = Runner(motion.spool_of(run.files), e, FFMPEG), threading.Event()
    r.alive()

    def loop() -> None:
        while not done.is_set():
            if not r.once():
                time.sleep(0.01)

    t = threading.Thread(target=loop)
    t.start()
    yield r
    r.stopping = True
    done.set()
    t.join(20)
    assert not t.is_alive()


def _draws(monkeypatch: pytest.MonkeyPatch, what: Any) -> None:
    monkeypatch.setattr(motion, "draw", lambda e, st, html, values, **kw: what(st, kw))


def test_it_is_there_only_while_it_gives_a_sign_of_life(run: Any) -> None:
    spool = motion.spool_of(run.files)
    assert motion.maker(run.files, run.studio) is None
    Runner(spool, Engine("engine-1:abc", {})).alive()
    e = motion.maker(run.files, run.studio)
    assert e is not None and e.version == "engine-1:abc" and e.page is None
    assert motion.maker(run.files, SimpleNamespace(STUDIO_MOTION_ENABLED=False)) is None  # type: ignore[arg-type]
    for bad in ({"at": time.time() - 90}, {"at": "now"}, {"version": "a b"}, {"version": 3}):
        note = {"at": time.time(), "version": "v", **bad}
        (spool.root / "runner.json").write_text(json.dumps(note))
        assert motion.maker(run.files, run.studio) is None, bad


async def test_a_page_goes_over_and_a_video_comes_back(
    run: Any, runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, Any]] = []
    seen: list[int] = []

    def draw(st: Any, kw: dict[str, Any]) -> None:
        asked.append(json.loads((st.work.parent / "request.json").read_text()))
        kw["on_frame"](3)
        time.sleep(0.1)
        kw["out"].write_bytes(b"video")

    _draws(monkeypatch, draw)
    await motion.isolated(run, ASK, tmp_path / "a.mp4", seen.append)
    assert (tmp_path / "a.mp4").read_bytes() == b"video"
    assert asked == [{k: v for k, v in ASK.items() if k != "name"}] and 3 in seen
    assert list(runner.spool.jobs.iterdir()) == []  # nothing stays


async def test_only_the_pages_own_faults_are_blamed_on_it(
    run: Any, runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(exc: Exception) -> Any:
        def draw(*_: Any) -> None:
            raise exc

        return draw

    for exc, status, code in (
        (StudioError(422, "motion_failed", "The graphic: x"), 422, "motion_failed"),
        (StudioError(403, "forbidden", "made up"), 503, "render_failed"),
        (RuntimeError("secret"), 503, "render_failed"),
        (Stopped(), 503, "render_failed"),
    ):
        _draws(monkeypatch, refuse(exc))
        with pytest.raises(StudioError) as e:
            await motion.isolated(run, ASK, tmp_path / "a.mp4", lambda n: None)
        assert (e.value.status, e.value.code) == (status, code)
        assert "secret" not in e.value.message
    _draws(monkeypatch, lambda *_: None)  # it says it is done, and there is no file
    with pytest.raises(StudioError) as e:
        await motion.isolated(run, ASK, tmp_path / "a.mp4", lambda n: None)
    assert e.value.status == 503


async def test_what_comes_back_is_not_trusted(
    run: Any, runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "motion.mp4").write_bytes(b"secret")

    def link_file(_: Any, kw: dict[str, Any]) -> None:
        kw["out"].symlink_to(secret / "motion.mp4")

    def link_folder(_: Any, kw: dict[str, Any]) -> None:
        kw["out"].parent.rmdir()
        kw["out"].parent.symlink_to(secret)

    def pipe(_: Any, kw: dict[str, Any]) -> None:
        os.mkfifo(kw["out"])

    for n, trick in enumerate((link_file, link_folder, pipe)):
        _draws(monkeypatch, trick)
        with pytest.raises(StudioError) as e:
            await motion.isolated(run, ASK, tmp_path / f"{n}.mp4", lambda n: None)
        assert e.value.code == "render_failed"
    assert (secret / "motion.mp4").read_bytes() == b"secret"  # tidying followed no link either
    monkeypatch.setattr(motion, "MAX_OUT", 4)
    _draws(monkeypatch, lambda _, kw: kw["out"].write_bytes(b"12345"))
    with pytest.raises(StudioError) as e:
        await motion.isolated(run, ASK, tmp_path / "big.mp4", lambda n: None)
    assert "too large" in e.value.message


async def test_a_link_never_leads_the_tidying_into_the_media(
    run: Any, runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "projects"
    (media / ("b" * 32)).mkdir(parents=True)
    (media / ("b" * 32) / "reel.mp4").write_bytes(b"reel")
    (media / "reel-1").mkdir()

    def swap(st: Any, _: Any) -> None:  # its own folder becomes a link
        job = st.work.parent
        job.rename(job.with_name("moved"))
        job.symlink_to(media / ("b" * 32))

    _draws(monkeypatch, swap)
    with pytest.raises(StudioError):
        await motion.isolated(run, ASK, tmp_path / "a.mp4", lambda n: None)
    (runner.spool.jobs / ("c" * 32)).symlink_to(media / ("b" * 32))  # and one is left behind
    _draws(monkeypatch, lambda _, kw: kw["out"].write_bytes(b"v"))
    await motion.isolated(run, ASK, tmp_path / "b.mp4", lambda n: None)
    assert [p.name for p in runner.spool.jobs.iterdir()] == ["moved"]
    assert (media / ("b" * 32) / "reel.mp4").read_bytes() == b"reel"
    # The whole folder as a link: nothing is done at all.
    runner.spool.jobs.rename(tmp_path / "old")
    runner.spool.jobs.symlink_to(media)
    with pytest.raises(StudioError):
        await motion.isolated(run, ASK, tmp_path / "c.mp4", lambda n: None)
    assert (media / ("b" * 32) / "reel.mp4").exists() and (media / "reel-1").is_dir()


async def test_stopping_ends_the_drawing(
    run: Any, runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun, ended = threading.Event(), threading.Event()

    def draw(st: Any, _: Any) -> None:
        begun.set()
        while not st.stop():
            time.sleep(0.01)
        ended.set()
        raise Stopped

    _draws(monkeypatch, draw)
    task = asyncio.create_task(motion.isolated(run, ASK, tmp_path / "a.mp4", lambda n: None))
    assert await asyncio.to_thread(begun.wait, 10)
    run.stop.set()
    with pytest.raises(Cancelled):
        await task
    assert await asyncio.to_thread(ended.wait, 10)
    # The next graphic finds the folder and removes it.
    run.stop.clear()
    _draws(monkeypatch, lambda _, kw: kw["out"].write_bytes(b"v"))
    for _ in range(200):
        if all((runner.spool.state(p.name) or {}).get("state") == "ended"
               for p in runner.spool.jobs.iterdir()):  # fmt: skip
            break
        await asyncio.sleep(0.01)
    await motion.isolated(run, ASK, tmp_path / "b.mp4", lambda n: None)
    assert list(runner.spool.jobs.iterdir()) == []


async def test_a_runner_that_is_away_keeps_nobody_waiting(run: Any, tmp_path: Path) -> None:
    spool = motion.spool_of(run.files)
    with pytest.raises(StudioError) as e:
        await motion.isolated(run, ASK, tmp_path / "a.mp4", lambda n: None)
    assert (e.value.status, e.value.code) == (503, "motion_runner_away")
    assert list(spool.jobs.iterdir()) == []  # taken back, so that it is not drawn for nobody


def test_a_page_that_was_interrupted_is_told_and_not_drawn_twice(run: Any) -> None:
    spool, rid = motion.spool_of(run.files), "a" * 32
    motion._hand_over(run.files, rid, {})
    assert spool.start(rid)
    r = Runner(spool, Engine("v", {}))
    r.recover()
    assert (spool.state(rid) or {})["code"] == "runner_restarted"
    assert not r.once()


@needs_engine
async def test_the_browser_draws_through_the_folder(run: Any, tmp_path: Path) -> None:
    e = engine.find(tmp_path, str(ENGINE), str(CHROME), sandbox=False)
    assert e is not None
    going = _running(run, e)
    next(going)
    try:
        await motion.isolated(run, ASK, tmp_path / "a.mp4", lambda n: None)
        from tests.test_studio_motion import _frames

        f = _frames(tmp_path / "a.mp4", (240, 320))
        assert len(f) == 5 and abs(f[0, 40, 40] - [255, 0, 0]).max() < 12
        bad = {**ASK, "html": PAGE.replace("seek(t){", "seek(t){nothing.here;")}
        with pytest.raises(StudioError) as err:
            await motion.isolated(run, bad, tmp_path / "b.mp4", lambda n: None)
        assert err.value.code == "motion_failed" and "nothing is not defined" in err.value.message
    finally:
        next(going, None)
