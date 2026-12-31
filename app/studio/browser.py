"""One page in a headless Chromium, driven over a pipe.

The page has no network: every request it makes is answered here, or refused. There is no debugging
port, no profile that outlives the page, and nothing of this process's environment in it.
Everything blocks: call it in a thread. `stop` is looked at while waiting.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import select
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from app.studio.errors import StudioError

ORIGIN = "https://studio.invalid"  # https: pages elsewhere get fewer browser features
MAX_MESSAGE = 256 * 1024 * 1024
FLAGS = (
    "--headless", "--remote-debugging-pipe", "--no-first-run", "--no-default-browser-check",
    "--disable-background-networking", "--disable-component-update", "--disable-sync",
    "--disable-extensions", "--disable-default-apps", "--disable-breakpad",
    "--disable-dev-shm-usage", "--mute-audio", "--no-pings", "--metrics-recording-only",
    "--host-resolver-rules=MAP * ~NOTFOUND",
    # Requests are answered over the pipe before any proxy. What does not go that way (WebRTC with
    # an address, for example) finds only a door that is closed.
    "--proxy-server=socks5://127.0.0.1:9", "--proxy-bypass-list=<-loopback>",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    # The same pixels on every machine: software drawing, plain sRGB, unhinted grey text.
    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--force-color-profile=srgb",
    "--font-render-hinting=none", "--disable-lcd-text", "--force-device-scale-factor=1",
)  # fmt: skip


class Stopped(Exception):
    pass


class PageFailed(StudioError):
    """The page did it, not the browser."""


Answer = Callable[[str], tuple[str, bytes] | None]


def _failed(message: str) -> StudioError:
    return StudioError(503, "engine_failed", message[:400])


class Page:
    """`answer(path)`: (media type, bytes) of ORIGIN/path, or None = 404."""

    def __init__(
        self, chrome: str, work: Path, answer: Answer, *, sandbox: bool = True,
        stop: Callable[[], bool] = lambda: False, room_mb: int | None = None,
    ) -> None:  # fmt: skip
        """`room_mb`: what a page that is not trusted may make the browser write."""
        self.answer, self.stop = answer, stop
        self._room, self._looked = room_mb, 0.0
        self._home = tempfile.TemporaryDirectory(dir=work, prefix="browser-")
        self.home = Path(self._home.name)
        self._id = 0
        self._in = b""
        self._session: str | None = None
        self.errors: list[str] = []
        self._start(chrome, sandbox)
        try:
            target = self._ask("Target.createTarget", {"url": "about:blank"})["targetId"]
            attached = self._ask("Target.attachToTarget", {"targetId": target, "flatten": True})
            self._session = attached["sessionId"]
            self._ask("Runtime.enable")
            self._ask("Page.enable")
            self._ask("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
            if room_mb is not None:
                self._ask("Storage.overrideQuotaForOrigin",
                          {"origin": ORIGIN, "quotaSize": 20 * 1024**2})  # fmt: skip
        except BaseException:
            self.close()
            raise

    def _start(self, chrome: str, sandbox: bool) -> None:
        # Chromium reads on 3 and writes on 4. Nothing else may sit there when the child starts.
        held = []
        while (fd := os.open("/dev/null", os.O_RDONLY)) <= 4:
            held.append(fd)
        held.append(fd)
        mine = [*os.pipe(), *os.pipe()]
        his_in, self._w, self._r, his_out = (
            fcntl.fcntl(x, fcntl.F_DUPFD_CLOEXEC, 10) for x in mine
        )
        for x in mine:
            os.close(x)

        def pipes() -> None:
            os.dup2(his_in, 3)
            os.dup2(his_out, 4)
            os.nice(10)

        home = self._home.name
        env = {"PATH": os.defpath, "HOME": home, "TMPDIR": home, "LC_ALL": "C.UTF-8", "TZ": "UTC"}
        argv = [chrome, *FLAGS, f"--user-data-dir={home}/profile"]
        if not sandbox:
            argv.append("--no-sandbox")
        try:
            self._p = subprocess.Popen(  # noqa: S603
                [*argv, "about:blank"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=env, cwd=home, start_new_session=True,
                pass_fds=(3, 4), preexec_fn=pipes,
            )  # fmt: skip
        except OSError as exc:
            os.close(self._w)
            os.close(self._r)
            self._home.cleanup()
            raise _failed(f"The browser could not be started: {exc.strerror}.") from None
        finally:
            for x in (*held, his_in, his_out):
                os.close(x)

    # --- the protocol ------------------------------------------------------------------------

    def _send(self, method: str, params: dict[str, Any] | None = None) -> int:
        self._id += 1
        msg: dict[str, Any] = {"id": self._id, "method": method, "params": params or {}}
        if self._session is not None:
            msg["sessionId"] = self._session
        data = memoryview(json.dumps(msg).encode() + b"\0")
        try:
            while data:
                data = data[os.write(self._w, data) :]
        except OSError:
            raise _failed("The browser ended unexpectedly.") from None
        return self._id

    def _next(self, until: float) -> dict[str, Any]:
        parts = [self._in]
        size = len(self._in)
        self._look()
        while b"\0" not in parts[-1]:
            self._look()
            if time.monotonic() > until:
                raise PageFailed(503, "engine_failed", "The page took too long.")
            if not select.select([self._r], [], [], 0.25)[0]:
                continue
            piece = os.read(self._r, 1 << 20)
            size += len(piece)
            if not piece or size > MAX_MESSAGE:
                raise _failed("The browser ended unexpectedly.")
            parts.append(piece)
        raw, self._in = b"".join(parts).split(b"\0", 1)
        msg: dict[str, Any] = json.loads(raw)
        return msg

    def _look(self) -> None:
        if self.stop():
            raise Stopped
        if self._room is None or (now := time.monotonic()) < self._looked + 2:
            return
        self._looked, used = now, 0
        for top, _, names in os.walk(self.home):
            for name in names:
                with contextlib.suppress(OSError):
                    used += os.lstat(Path(top, name)).st_blocks * 512
        if used > self._room * 1024**2:
            raise PageFailed(503, "engine_failed", "The page stores too much.")

    def _ask(
        self, method: str, params: dict[str, Any] | None = None, timeout_s: float = 60
    ) -> dict[str, Any]:
        want, until = self._send(method, params), time.monotonic() + timeout_s
        while True:
            msg = self._next(until)
            if msg.get("id") == want:
                if "error" in msg:
                    raise _failed(f"{method}: {msg['error'].get('message')}")
                result: dict[str, Any] = msg.get("result", {})
                return result
            self._event(msg)

    def _event(self, msg: dict[str, Any]) -> None:
        p = msg.get("params") or {}
        match msg.get("method"):
            case "Fetch.requestPaused":
                self._serve(p)
            case "Runtime.exceptionThrown":
                d = p["exceptionDetails"]
                self.errors.append(
                    str((d.get("exception") or {}).get("description") or d.get("text"))[:400]
                )
            case "Inspector.targetCrashed" | "Target.targetCrashed":
                raise _failed("The page crashed.")

    def _serve(self, p: dict[str, Any]) -> None:
        url = urlsplit(p["request"]["url"])
        found = None
        if f"{url.scheme}://{url.netloc}" == ORIGIN:
            found = self.answer(unquote(url.path).lstrip("/"))
        elif url.scheme in ("data", "blob"):
            self._send("Fetch.continueRequest", {"requestId": p["requestId"]})
            return
        kind, body = found or ("text/plain", b"")
        self._send(
            "Fetch.fulfillRequest",
            {
                "requestId": p["requestId"], "responseCode": 200 if found else 404,
                "responseHeaders": [
                    {"name": "Content-Type", "value": kind},
                    {"name": "Cache-Control", "value": "no-store"},
                    {"name": "Content-Security-Policy",
                     "value": f"default-src {ORIGIN} data: blob: 'unsafe-inline'"},
                ],
                "body": base64.b64encode(body).decode(),
            },
        )  # fmt: skip

    # --- what callers use --------------------------------------------------------------------

    def open(self, path: str, ready: str, timeout_s: float = 60) -> None:
        """Load a page and wait until the expression `ready` is true."""
        self._ask("Page.navigate", {"url": f"{ORIGIN}/{path}"}, timeout_s)
        until = time.monotonic() + timeout_s
        while (
            not self._ask("Runtime.evaluate", {"expression": ready}).get("result", {}).get("value")
        ):
            if self.errors:
                raise PageFailed(503, "engine_failed", f"The page failed: {self.errors[0]}"[:400])
            if time.monotonic() > until:
                raise PageFailed(503, "engine_failed", "The page did not start.")
            time.sleep(0.05)

    def call(self, function: str, *args: Any, timeout_s: float = 120) -> Any:
        """await window.<function>(...args), as JSON."""
        out = self._ask(
            "Runtime.evaluate",
            {
                "expression": f"{function}(...{json.dumps(args)})",
                "awaitPromise": True, "returnByValue": True,
            },
            timeout_s,
        )  # fmt: skip
        if d := out.get("exceptionDetails"):
            said = str((d.get("exception") or {}).get("description") or d.get("text"))
            raise PageFailed(503, "engine_failed", said.split("\n")[0][:400])
        return out.get("result", {}).get("value")

    def size(self, width: int, height: int) -> None:
        """The page is exactly this large, one point a pixel."""
        self._ask(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
        )

    def picture(self) -> bytes:
        """What the page shows now, as PNG."""
        out = self._ask("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True})
        return base64.b64decode(out["data"])

    def close(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._p.pid, signal.SIGKILL)
        self._p.wait()
        for fd in (self._r, self._w):
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            self._home.cleanup()

    def __enter__(self) -> Page:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
