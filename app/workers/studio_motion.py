"""Isolated drawing of motion graphics: python -m app.workers.studio_motion

Runs in its own container (deploy/compose.studio-motion.yaml, docs/60-studio-motion.md) that has
only the exchange folder and, read-only, the drawing engine: no network, no .env, no database, no
Redis, no media. The pages run scripts that people and models wrote, so nothing here is worth
reaching. It takes one page at a time from the spool (app/studio/spool.py), draws it with
app/studio/motion.py and writes what happened. Which pages are drawn and what becomes of the video
is the Studio worker's business.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.heartbeat import touch_heartbeat_file
from app.studio import engine, media, motion
from app.studio.browser import Stopped
from app.studio.compositor import Studio
from app.studio.engine import Engine
from app.studio.errors import StudioError
from app.studio.spool import Spool
from app.workers.studio_creative import sweep

IDLE_S = 1.0
ALIVE_S = 15.0
REPORT_S = 1.0


class Runner:
    def __init__(self, spool: Spool, e: Engine, ffmpeg: str = "ffmpeg") -> None:
        self.spool, self.engine, self.ffmpeg = spool, e, ffmpeg
        self.stopping = False
        self.busy = False

    def alive(self) -> None:
        touch_heartbeat_file()
        with contextlib.suppress(OSError):  # a full disk must not end a job
            self.spool.alive(self.engine.version, self.busy, [])

    def recover(self) -> None:
        """Pages that an earlier process of this container left half drawn."""
        for p in self.spool.jobs.iterdir() if self.spool.jobs.is_dir() else ():
            if (st := self.spool.state(p.name)) and st.get("state") == "running":
                self.spool.end(p.name, code="runner_restarted", message="Drawing was interrupted.")

    def once(self) -> bool:
        for run in self.spool.waiting():
            if motion.RUN_ID.fullmatch(run) and self.spool.start(run):
                self.busy = True
                try:
                    said = self.draw(run)
                finally:
                    self.busy = False
                    sweep()  # before the result: nothing of the page may write after it
                with contextlib.suppress(OSError):  # its folder was taken away meanwhile
                    self.spool.end(run, **said)
                return True
        return False

    def _reporter(self, run: str) -> Callable[[int], None]:
        last = 0.0

        def on_frame(n: int) -> None:
            nonlocal last
            if (now := time.monotonic()) - last > REPORT_S:
                last = now
                with contextlib.suppress(OSError):
                    self.spool.report(run, {"frame": n})

        return on_frame

    def draw(self, run: str) -> dict[str, Any]:
        job = self.spool.job(run)
        work = job / "work"
        try:
            p = json.loads((job / "request.json").read_text())
            rate = media.frame_rate(p["fps"])
            if rate is None:
                raise ValueError("fps")
            st = Studio(
                self.ffmpeg, {}, work, stop=lambda: self.stopping or (job / "cancel").exists()
            )
            motion.draw(
                self.engine, st, p["html"], p["values"], size=(int(p["width"]), int(p["height"])),
                fps=rate, frames=int(p["frames"]), out=work / "out" / "motion.mp4",
                on_frame=self._reporter(run),
            )  # fmt: skip
        except Stopped:
            return {"code": "stopped", "message": "Drawing was stopped."}
        except StudioError as exc:
            return {"code": exc.code, "message": exc.message}
        except Exception as exc:  # one page must not end the runner
            return {"code": "runner_error", "message": type(exc).__name__}
        return {}


def main() -> int:
    env = os.environ
    root = Path(env.get("MOTION_DIR", "/motion"))
    if not root.is_dir() or not os.access(root, os.W_OK):
        print(f"the exchange folder {root} is not there or cannot be written", file=sys.stderr)
        return 1
    e = engine.find(root, env.get("STUDIO_ENGINE_DIR", "/opt/studio-engine"),
                    env.get("STUDIO_ENGINE_BROWSER", "/opt/studio-engine/browser/run"),
                    sandbox=False)  # fmt: skip
    if e is None or e.page is None:
        print("no drawing engine for this version of Studio is mounted", file=sys.stderr)
        return 1
    runner = Runner(Spool(root), e, env.get("MUSIC_FFMPEG_PATH", "ffmpeg"))

    def stop(*_: Any) -> None:
        runner.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    runner.recover()
    done = threading.Event()

    def beat() -> None:
        while True:
            runner.alive()
            if done.wait(ALIVE_S):
                return

    threading.Thread(target=beat, daemon=True).start()
    while not runner.stopping:
        if not runner.once():
            time.sleep(IDLE_S)
    done.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
