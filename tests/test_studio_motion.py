"""Motion graphics made of HTML: what is refused, and that the browser draws what is asked."""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.studio import browser, engine, motion
from app.studio.compositor import Studio
from app.studio.errors import StudioError
from tests.test_studio_engine import CHROME, needs_engine
from tests.test_studio_engine import PAGE as ENGINE

FFMPEG = os.environ.get("MUSIC_FFMPEG_PATH") or "ffmpeg"
PAGE = """<!doctype html><html data-composition-variables='[
 {"id":"colour","type":"color","label":"Colour","default":"#ff0000"},
 {"id":"word","type":"string","label":"Word","default":"None"}]'><head><style>
 body{margin:0;background:#000} #a{position:absolute;top:0;left:0;width:80px;height:80px;
 background:var(--colour);animation:go 1s linear both}
 @keyframes go{to{transform:translateX(160px)}}
 #late{position:absolute;top:120px;left:0;width:80px;height:80px;background:#00f;
 animation:fade 1s linear both} @keyframes fade{from{opacity:0}}
 #js{position:absolute;top:240px;left:0;height:80px;background:#0f0}
</style></head><body><div data-composition-id="main" data-width="240" data-height="320"
 data-duration="2"><div id="a"></div><div id="late" data-start="1" data-duration="0.5"></div>
 <div id="js"></div><i data-var="word" hidden></i></div><script>
 window.__timelines.main = {pause(){},
 seek(t){document.getElementById('js').style.width = t*100+'px'}}
</script></body></html>"""


def test_the_page_is_read_as_text_and_says_its_size() -> None:
    assert motion.check(PAGE) == {"width": 240, "height": 320, "duration": 2}
    bad = {
        "<div data-composition-id=x></div><script src=https://a.b/gsap.js></script>": "gsap",
        "<div data-composition-id=x><img src='//a.b/c.png'></div>": "network",
        "<div data-composition-id=x><iframe></iframe></div>": "iframe",
        "<div data-composition-id=x data-width=wide></div>": "data-width",
        "<div></div>": "data-composition-id",
        "<div data-composition-id=x>\0</div>": "NUL",
    }
    for html, word in bad.items():
        with pytest.raises(StudioError) as e:
            motion.check(html)
        assert e.value.status == 422 and word in e.value.message
    with pytest.raises(StudioError) as e:
        motion.check("<div data-composition-id=x>" + "x" * motion.MAX_HTML)
    assert e.value.status == 413
    # A link that a person could click, and a picture inside the page, load nothing.
    motion.check(
        "<b data-composition-id=x><a href=https://a.b>x</a><img src='data:image/png,'></b>"
    )


def test_values_cannot_leave_their_script() -> None:
    page = motion.document("<html><head></head></html>", {"a": "</script><script>alert(1)"})
    assert "</script><script>alert(1)" not in page
    assert page.index("window.__values") < page.index("</head>")
    # A page without a head: the runtime still comes first.
    assert motion.document("<!DOCTYPE html><p>x", {}).index("__values") < 60


def test_unclosed_tags_do_not_hold_the_worker() -> None:
    """The search must not read the rest of the page again for every one of them."""
    page = "<div data-composition-id=x></div>" + "<head " * ((motion.MAX_HTML - 100) // 6)
    motion.check(page)
    began = time.process_time()
    motion.document(page, {})
    assert time.process_time() - began < 2


@pytest.fixture
def made(tmp_path: Path) -> engine.Engine:
    e = engine.find(tmp_path, str(ENGINE), str(CHROME), sandbox=False)
    assert e is not None and e.page is not None
    return e


def _frames(path: Path, size: tuple[int, int]) -> Any:
    raw = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True,
    ).stdout  # fmt: skip
    return np.frombuffer(raw, np.uint8).reshape(-1, size[1], size[0], 3).astype(int)


def _draw(made: Any, tmp: Path, html: str, values: dict[str, Any], name: str, n: int = 20) -> Any:
    out = tmp / name
    st = Studio(FFMPEG, {}, tmp)
    motion.draw(
        made, st, html, values, size=(240, 320), fps=Fraction(10), frames=n, out=out
    )  # fmt: skip
    return _frames(out, (240, 320))


@needs_engine
def test_every_frame_is_the_moment_that_was_asked_for(made: Any, tmp_path: Path) -> None:
    f = _draw(made, tmp_path, PAGE, {"colour": "#ffff00"}, "a.mp4")
    assert len(f) == 20
    assert np.abs(f[0, 40, 40] - [255, 255, 0]).max() < 12  # the value, not the default
    assert f[5, 40, 40].max() < 12 and np.abs(f[5, 40, 120] - [255, 255, 0]).max() < 12
    # The second part begins at 1 s with an animation of its own and ends at 1.5 s.
    assert f[9, 160, 40].max() < 12 and f[10, 160, 40].max() < 12
    assert 100 < f[14, 160, 40][2] < 210 and f[15, 160, 40].max() < 12
    # The page's own timeline.
    assert f[10, 280, 90][1] > 200 and f[10, 280, 110][1] < 60


@needs_engine
def test_two_runs_are_the_same_and_the_network_is_closed(made: Any, tmp_path: Path) -> None:
    page = PAGE.replace(
        "</body>",
        "<script>window.addEventListener('seek',()=>{document.body.style.background="
        "`rgb(${Math.floor(Math.random()*255)},0,${new Date().getSeconds()})`});"
        "fetch('https://example.com').then(()=>{document.body.innerHTML='out'},()=>0)</script></body>",
    )
    a = _draw(made, tmp_path, page, {}, "a.mp4", 6)
    b = _draw(made, tmp_path, page, {}, "b.mp4", 6)
    assert (a == b).all()
    assert np.abs(a[0, 40, 40] - [255, 0, 0]).max() < 12  # nothing was replaced by an answer


@needs_engine
def test_a_page_that_fails_says_why(made: Any, tmp_path: Path) -> None:
    with pytest.raises(StudioError) as e:
        _draw(made, tmp_path, PAGE.replace("seek(t){", "seek(t){nothing.here;"), {}, "a.mp4", 3)
    assert "nothing is not defined" in e.value.message
    assert e.value.status == 422  # not tried again


def test_sizes_have_to_be_numbers() -> None:
    for bad in ("inf", "nan", "1e400"):
        with pytest.raises(StudioError) as e:
            motion.check(PAGE.replace('data-width="240"', f"data-width={bad}"))
        assert e.value.status == 422


@needs_engine
def test_a_page_cannot_hold_the_server_or_fill_its_disk(
    made: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(motion, "time_for", lambda _: 6.0)
    with pytest.raises(StudioError) as e:
        _draw(made, tmp_path, PAGE.replace("seek(t){", "seek(t){for(;;);"), {}, "a.mp4", 3)
    assert (e.value.status, e.value.code) == (422, "motion_too_slow")
    monkeypatch.setattr(motion, "time_for", lambda _: 15.0)
    fill = (
        "<script>window.kept=[];(async()=>{for(;;){const b=new Blob([new Uint8Array(3e7).map(()=>"
        "Math.random()*255)]);kept.push(b);try{const d=await navigator.storage.getDirectory();"
        "const f=await d.getFileHandle('f'+kept.length,{create:true});const w=await "
        "f.createWritable();await w.write(b);await w.close();window.wrote=(window.wrote||0)+1}"
        "catch(e){window.full=1}await new Promise(r=>setTimeout(r,20))}})()</script></body>"
    )
    big = 0
    look = browser.Page._look

    def watch(self: Any) -> None:
        nonlocal big
        big = max(big, sum(p.lstat().st_blocks * 512 for p in self.home.rglob("*") if p.is_file()))
        look(self)

    monkeypatch.setattr(browser.Page, "_look", watch)
    monkeypatch.setattr(motion, "ROOM_MB", 100)
    with contextlib.suppress(StudioError):
        _draw(made, tmp_path, PAGE.replace("</body>", fill), {}, "b.mp4", 60)
    assert big < 400e6, big


@needs_engine
def test_a_page_reaches_nobody_with_webrtc_either(made: Any, tmp_path: Path) -> None:
    tcp = socket.create_server(("127.0.0.1", 0))
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    for s in (tcp, udp):
        s.settimeout(0.2)
    call = (
        "<script>const c=new RTCPeerConnection({iceServers:["
        f"{{urls:'turn:127.0.0.1:{tcp.getsockname()[1]}?transport=tcp',username:'x',credential:'y'}},"
        f"{{urls:'stun:127.0.0.1:{udp.getsockname()[1]}'}}]}});c.createDataChannel('x');"
        "c.createOffer().then(o=>c.setLocalDescription(o));</script></body>"
    )
    _draw(made, tmp_path, PAGE.replace("</body>", call), {}, "a.mp4", 60)
    with pytest.raises(TimeoutError):
        tcp.accept()
    with pytest.raises(TimeoutError):
        udp.recv(100)
