"""Studio's own compositor: which timelines it draws, and that the pixels and samples are the ones
the document describes. The pictures are made and read with the real FFmpeg (docs/54-studio.md)."""

from __future__ import annotations

import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.core.config import Settings
from app.studio import compositor, drawable, media
from app.studio.compositor import Source, Stopped, Studio
from app.studio.drawable import colour, value
from app.studio.errors import StudioError

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
W, H, FPS = 80, 160, 25
SANS = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


def clip(cid: str, track: str, **kw: Any) -> dict[str, Any]:
    place = {"x": 50, "y": 50, "scale": 1, "rotation": 0, "opacity": 1, **kw.pop("at", {})}
    return {
        "id": cid, "sceneId": "s1", "track": track, "trackId": track, "start": 0, "duration": 25,
        "sourceIn": 0, "sourceFps": 25, "extend": "none", "speed": 1, "volume": 1,
        "transform": place, "keyframes": [], "fadeIn": 0, "fadeOut": 0, "hidden": False, **kw,
    }  # fmt: skip


def box(cid: str, fill: str, w: float = 100, h: float = 100, **kw: Any) -> dict[str, Any]:
    shape = {"kind": "rect", "fill": fill, "stroke": "", "strokeWidth": 0, "w": w, "h": h}
    return clip(cid, "shape", shape=shape, **kw)


def timeline(*clips: dict[str, Any], scenes: Any = None, **kw: Any) -> dict[str, Any]:
    cut = {"type": "cut", "frames": 0}
    kinds = ("video", "image", "shape", "text", "voiceover", "music", "adjustment")
    return {
        "schema": 4, "fps": FPS, "width": W, "height": H, "clips": list(clips),
        "scenes": scenes or [{"id": "s1", "duration": 25, "background": "#000000",
                              "transition": cut}],
        "tracks": [{"id": k, "type": k, "volume": 1} for k in kinds], **kw,
    }  # fmt: skip


# --- rules -----------------------------------------------------------------------------------


def test_what_is_drawn_and_what_is_refused() -> None:
    ok = timeline(box("a", "#ff0000"), clip("b", "image", assetId="i", fit="cover"))
    assert drawable.picture(ok, "s1") == ([], ["layers", "layout", "shape"])
    for change, name in (
        ({"particles": {"count": 1}}, "particles"),
        ({"effects": [{"id": "glow", "on": True}]}, "effects"),
        ({"adjust": {"brightness": 1.2, "contrast": 1}}, "adjust"),
        ({"parentId": "a"}, "parentId"),
        ({"keyframes": [{"frame": 0, "prop": "fx:x:y", "value": 1}]}, "keyframes:fx"),
        ({"keyframes": [{"frame": 0, "prop": "x", "value": 1, "easing": "spring"}]},
         "easing:spring"),
        ({"mask": "rounded"}, "mask:rounded"),
        ({"playback": {"mode": "reverse"}}, "playback:reverse"),
        ({"transform": {"anchorX": 0}}, "anchor"),
    ):  # fmt: skip
        no, _ = drawable.picture(timeline(clip("b", "image", assetId="i", **change)), "s1")
        assert no == [name]
    # Switched off, neutral or hidden: nothing to refuse.
    quiet = {"effects": [{"id": "glow", "on": False}], "adjust": {"brightness": 1, "blur": 0}}
    assert not drawable.picture(timeline(clip("b", "image", assetId="i", **quiet)), "s1")[0]
    assert not drawable.picture(timeline(clip("b", "adjustment", hidden=True)), "s1")[0]
    assert drawable.picture(timeline(clip("b", "adjustment")), "s1")[0] == ["track:adjustment"]
    assert drawable.picture(timeline(clip("b", "text", text="x", words=[{}])), "s1")[0] == ["words"]


def test_a_transition_needs_both_scenes() -> None:
    def scenes(kind: str, **kw: Any) -> list[dict[str, Any]]:
        move = {"type": kind, "frames": 5}
        return [{"id": "s1", "duration": 9, "transition": {"type": "cut", "frames": 0}, **kw},
                {"id": "s2", "duration": 9, "transition": move}]  # fmt: skip

    t = timeline(scenes=scenes("slide", camera={"keyframes": [{"frame": 0}]}))
    assert drawable.picture(t, "s2")[0] == ["camera"]
    assert drawable.picture(timeline(scenes=scenes("glitch")), "s2")[0] == ["transition:glitch"]
    over = box("a", "#fff", sceneId=None)
    assert drawable.picture(timeline(over, scenes=scenes("push")), "s2")[0] == [
        "transition:push_under_overlay"
    ]
    assert not drawable.picture(timeline(over, scenes=scenes("crossfade")), "s2")[0]


def test_sound_rules() -> None:
    a = clip("a", "music", assetId="m", speed=2, fadeIn=5)
    assert drawable.sound(timeline(a), [a]) == ([], ["fades", "speed"])
    fx = {**a, "audioFx": {"low": 3, "mid": 0, "high": 0, "compress": 0, "limit": False}}
    assert drawable.sound(timeline(fx), [fx])[0] == ["audioFx"]


def test_values_between_keyframes() -> None:
    def at(frame: float, **k: Any) -> float:
        rows = [{"prop": "x", "frame": 10, "value": 0, **k}, {"prop": "x", "frame": 20, "value": 8}]
        return value(rows, "x", frame, 5)

    assert value([], "x", 3, 5) == 5
    assert [at(0), at(15), at(99)] == [0, 4, 8]
    assert at(19, easing="hold") == 0 and at(20, easing="hold") == 8
    # CSS `ease` is 0.8024 at half time.
    assert at(15, easing="bezier", bezier=[0.25, 0.1, 0.25, 1]) == pytest.approx(6.419, abs=0.01)
    assert at(15, easing="inout") == pytest.approx(4) and at(15, easing="in") == pytest.approx(1)


def test_colours() -> None:
    assert colour("#f00") == colour("#ff0000") == colour("rgb(255, 0, 0)") == (1, 0, 0, 1)
    assert colour("rgba(0,0,0,.5)") == (0, 0, 0, 0.5) and colour("#00000080") is not None
    assert colour("linear-gradient(red, blue)") is None and colour("red") is None


# --- pixels ----------------------------------------------------------------------------------


def ffmpeg(*args: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True
    ).stdout


@pytest.fixture
def st(tmp_path: Path) -> Studio:
    (tmp_path / "fonts").mkdir()
    return Studio("ffmpeg", {}, tmp_path / "fonts", tmp_path)


def shot(st: Studio, t: dict[str, Any], n: int = 0, index: int = 0) -> Any:
    """Frame n of a scene as 0..255."""
    for i, px in enumerate(compositor.frames(st, t, index)):
        if i == n:
            return np.round(px * 255).astype(int)
    raise AssertionError("no such frame")


def test_layers_opacity_and_blending(st: Studio) -> None:
    t = timeline(box("a", "#804020"), box("b", "#ffffff", 50, 50, at={"x": 25, "y": 25}))
    px = shot(st, t)
    assert px[10, 10].tolist() == [255, 255, 255] and px[100, 60].tolist() == [128, 64, 32]
    # The upper left quarter exactly, not a pixel more.
    assert (px[:80, :40] == 255).all() and (px[80:] == [128, 64, 32]).all()
    t["clips"][1]["transform"]["opacity"] = 0.5
    assert shot(st, t)[10, 10].tolist() == [192, 160, 144]
    for mode, want in (("multiply", [128, 64, 32]), ("difference", [127, 191, 223]),
                       ("screen", [255, 255, 255]), ("darken", [128, 64, 32])):  # fmt: skip
        t["clips"][1] |= {"blend": mode, "transform": {**t["clips"][1]["transform"], "opacity": 1}}
        assert shot(st, t)[10, 10].tolist() == want, mode


def test_moving_turning_and_fading(st: Studio) -> None:
    keys = [{"prop": "x", "frame": 0, "value": 0}, {"prop": "x", "frame": 20, "value": 100}]
    t = timeline(box("a", "#ffffff", 25, 12.5, keyframes=keys))
    for n, middle in ((0, 0), (10, 40), (20, 80)):
        row = shot(st, t, n)[80, :, 0]
        on = np.flatnonzero(row > 127)
        assert (on.min(), on.max()) == (max(middle - 10, 0), min(middle + 10, W) - 1)
    # A flat bar turned by 90 degrees is a tall one.
    t = timeline(box("a", "#ffffff", 50, 5, at={"rotation": 90}))
    px = shot(st, t)[..., 0] > 127
    assert (int(px.any(axis=1).sum()), int(px.any(axis=0).sum())) == (40, 8)
    t = timeline(box("a", "#ffffff", fadeIn=10, fadeOut=5))
    assert [int(shot(st, t, n)[5, 5, 0]) for n in (0, 5, 12, 24)] == [0, 128, 255, 51]


def test_a_circle_has_smooth_edges(st: Studio) -> None:
    t = timeline(box("a", "#ffffff", 50, 25))
    t["clips"][0]["shape"]["kind"] = "circle"
    px = shot(st, t)[..., 0]
    assert px[80, 40] == 255 and px[61, 21] == 0
    assert px.sum() / 255 == pytest.approx(np.pi * 20 * 20, rel=0.02)


def two(kind: str, **move: Any) -> dict[str, Any]:
    return timeline(
        box("a", "#ff0000"), box("b", "#0000ff", sceneId="s2"),
        scenes=[{"id": "s1", "duration": 25, "transition": {"type": "cut", "frames": 0}},
                {"id": "s2", "duration": 25, "transition": {"type": kind, "frames": 10, **move}}],
    )  # fmt: skip


@pytest.mark.parametrize(
    ("kind", "move", "left", "right"),
    [
        ("crossfade", {}, [128, 0, 128], [128, 0, 128]),
        ("fade", {}, [0, 0, 128], [0, 0, 128]),
        ("fade", {"color": "#ffffff"}, [128, 128, 255], [128, 128, 255]),
        ("slide", {"direction": "left"}, [255, 0, 0], [0, 0, 255]),
        ("push", {"direction": "right"}, [0, 0, 255], [255, 0, 0]),
        ("wipe", {"direction": "right"}, [0, 0, 255], [255, 0, 0]),
    ],
)
def test_transitions(st: Studio, kind: str, move: Any, left: Any, right: Any) -> None:
    px = shot(st, two(kind, **move), 5, 1)
    assert (px[80, 10].tolist(), px[80, 70].tolist()) == (left, right)
    assert shot(st, two(kind, **move), 10, 1)[80, 10].tolist() == [0, 0, 255]


def test_a_push_moves_both_and_a_wipe_moves_none(st: Studio) -> None:
    def stripes(kind: str) -> Any:
        t = two(kind, direction="left")
        t["clips"].append(box("c", "#00ff00", 10, 100, at={"x": 5}))  # at the left edge
        return shot(st, t, 3, 1)[80, :, 1]

    assert stripes("push")[4] == 0 and stripes("wipe")[4] == 255 == stripes("slide")[4]


@needs_ffmpeg
def test_video_frames_by_number(st: Studio, tmp_path: Path) -> None:
    src = tmp_path / "v.mkv"  # lossless grey: frame n has the value 4n
    ffmpeg("-f", "lavfi", "-i", "color=black:s=40x80:r=25:d=2", "-vf",
           "format=gray,geq=lum='4*N'", "-c:v", "ffv1", str(src))  # fmt: skip
    facts = {"kind": "video", "width": 40, "height": 80, "fps": "25", "frames": 50}
    st.sources["v"] = Source(src, facts)

    def shown(n: int, **kw: Any) -> int:
        t = timeline(clip("a", "video", assetId="v", **kw))
        return round(int(shot(st, t, n)[80, 40, 0]) / 4)

    assert [shown(n) for n in (0, 1, 24)] == [0, 1, 24]
    assert shown(3, sourceIn=20) == 23 and shown(10, speed=2) == 20 and shown(9, speed=0.5) == 4
    assert shown(5, sourceIn=48) == 0  # ended: the background
    assert shown(5, sourceIn=48, extend="hold") == 49
    assert shown(5, sourceIn=46, extend="loop") == 47


@needs_ffmpeg
def test_fit_crop_and_mask(st: Studio, tmp_path: Path) -> None:
    src = tmp_path / "i.png"  # red left half, blue right half
    ffmpeg("-f", "lavfi", "-i", "color=red:s=80x80", "-f", "lavfi", "-i", "color=blue:s=80x80",
           "-filter_complex", "hstack", "-frames:v", "1", str(src))  # fmt: skip
    st.sources["i"] = Source(src, {"kind": "image", "width": 160, "height": 80})

    def px(**kw: Any) -> Any:
        return shot(st, timeline(clip("a", "image", assetId="i", **kw)))

    whole = px(fit="contain")
    assert whole[50, 5].tolist() == [0, 0, 0] and (whole[65:95, 5, 0] > 250).all()
    full = px(fit="cover")
    assert full[5, 5, 0] > 250 and full[155, 75, 2] > 250
    # What cover hides stays hidden when the layer is made smaller.
    small = px(fit="cover", at={"scale": 0.5})
    assert small[80, 18].sum() == 0 and small[80, 22, 0] > 250
    cut = px(fit="contain", crop={"l": 50, "t": 0, "r": 0, "b": 0})
    assert cut[80, 20].sum() == 0 and cut[80, 60, 2] > 250
    assert px(fit="cover", mask="circle")[20, 40].sum() == 0


@needs_ffmpeg
@pytest.mark.skipif(not SANS.is_file(), reason="needs DejaVu")
def test_text_with_the_exact_font_or_none(st: Studio) -> None:
    def words(text: str, **style: Any) -> dict[str, Any]:
        look = {"font": "Geist", "size": 20, "color": "#ffffff", "weight": 400, "align": "center"}
        return clip("t", "text", text=text, style={**look, **style})

    assert compositor.text_problem(st.fonts, words("Hi")) == "font:Geist-400"
    shutil.copy(SANS, st.fonts / "Geist-400.ttf")
    assert compositor.text_problem(st.fonts, words("Hi")) is None
    assert compositor.text_problem(st.fonts, words("Hi", weight=700)) == "font:Geist-700"
    assert compositor.text_problem(st.fonts, words("నమ")) == "font:Geist_lacks_U+0C28"
    px = shot(st, timeline(words("HH\nH")))[..., 0]
    rows, cols = np.flatnonzero(px.max(axis=1) > 127), np.flatnonzero(px.max(axis=0) > 127)
    assert abs((cols[0] + cols[-1]) / 2 - 39.5) <= 1  # centred
    assert 24 <= rows[-1] - rows[0] <= 34  # two lines, 1.2 sizes apart
    left = shot(st, timeline(words("HH\nH", align="left")))[..., 0]
    assert left[rows[-1], cols[0]] > 127 > px[rows[-1], cols[0]]
    # Nothing in the text is a command.
    assert shot(st, timeline(words("%{n}", size=10))).max() > 200
    with pytest.raises(StudioError, match="wider"):
        shot(st, timeline(words("H" * 30)))


@needs_ffmpeg
def test_a_part_has_its_frames_and_can_be_stopped(st: Studio, tmp_path: Path) -> None:
    out, seen = tmp_path / "part.mp4", []
    compositor.draw(st, two("slide"), 1, out, Fraction(FPS), seen.append)
    raw = ffmpeg("-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")
    px = np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3)
    assert len(px) == 25 == seen[-1]
    assert abs(px[20, 80, 40].astype(int) - [0, 0, 255]).max() <= 6  # colours survive encoding
    st.stop = lambda: len(seen) > 27
    with pytest.raises(Stopped):
        compositor.draw(st, two("slide"), 1, out, Fraction(FPS), seen.append)


@needs_ffmpeg
async def test_drawn_parts_and_the_mix_make_one_video(
    st: Studio, tmp_path: Path, settings: Settings
) -> None:
    """The way of a real export: two scenes, the mix, joined without encoding the picture again."""
    ffmpeg("-f", "lavfi", "-i", "sine=440:r=48000:d=2", str(tmp_path / "tone.wav"))
    st.sources["tone"] = Source(tmp_path / "tone.wav", {"kind": "audio", "audio": "pcm"})
    t = two("wipe")
    tone = clip("m", "music", assetId="tone", sceneId=None, duration=50)
    pieces = [tmp_path / f"{i}.mp4" for i in (0, 1)]
    for i, piece in enumerate(pieces):
        compositor.draw(st, t, i, piece, Fraction(FPS))
    compositor.mix(st, t, [tone], tmp_path / "mix.wav")
    ffmpeg(*media.sound_args(tmp_path / "mix.wav", tmp_path / "mix.mp4", seconds=2, threads=1))
    (tmp_path / "list.txt").write_text(media.list_file(pieces))
    out = tmp_path / "export.mp4"
    ffmpeg(
        *media.join_args(
            tmp_path / "list.txt", out, fps=Fraction(FPS), threads=1, sound=tmp_path / "mix.mp4"
        )
    )
    facts = await media.MediaTools(settings).probe(out, "video/mp4")
    assert (facts["frames"], facts["constantRate"], facts["audio"]) == (50, True, "aac")
    raw = ffmpeg("-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")
    px = np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3)
    assert px[24, 80, 40, 0] > 245 and px[49, 80, 40, 2] > 245


# --- sound -----------------------------------------------------------------------------------


@needs_ffmpeg
def test_the_mix_is_the_sum_of_its_clips(st: Studio, tmp_path: Path) -> None:
    for name, level in (("one", 0.5), ("two", 0.25)):
        ffmpeg("-f", "lavfi", "-i", f"aevalsrc={level}|{level}:s=48000:d=1", "-c:a", "pcm_f32le",
               str(tmp_path / f"{name}.wav"))  # fmt: skip
        st.sources[name] = Source(tmp_path / f"{name}.wav", {"kind": "audio", "audio": "pcm"})
    a = clip("a", "music", assetId="one", fadeIn=5)
    b = clip("b", "voiceover", assetId="two", start=10, duration=10, volume=2)
    t = timeline(a, b)
    t["tracks"][5]["volume"] = 0.5

    def mixed() -> tuple[Any, dict[str, Any]]:
        out = tmp_path / "mix.wav"
        report = compositor.mix(st, t, [a, b], out)
        raw = ffmpeg("-i", str(out), "-f", "f32le", "pipe:1")
        return np.frombuffer(raw, np.float32).reshape(-1, 2), report

    px, report = mixed()
    second = 48000 // FPS
    assert len(px) == 48000
    assert px[0, 0] == 0 and px[int(2.5 * second), 0] == pytest.approx(0.125, abs=0.001)
    assert px[8 * second, 1] == pytest.approx(0.25, abs=0.001)
    assert px[15 * second, 0] == pytest.approx(0.75, abs=0.001)
    assert px[22 * second, 0] == pytest.approx(0.25, abs=0.001)
    assert report == {"peak": 0.75, "clippedSamples": 0}
    a["keyframes"] = [{"prop": "volume", "frame": 0, "value": 4}]
    _, report = mixed()
    assert report["peak"] > 1 and report["clippedSamples"] > 0
    t["tracks"][5]["muted"] = True
    assert mixed()[0][8 * second, 0] == 0


@needs_ffmpeg
def test_looped_and_faster_sound(st: Studio, tmp_path: Path) -> None:
    src = tmp_path / "s.wav"
    ffmpeg("-f", "lavfi", "-i", "aevalsrc=t:s=48000:d=0.4", "-c:a", "pcm_f32le", str(src))
    st.sources["s"] = Source(src, {"kind": "audio", "audio": "pcm"})
    out = tmp_path / "mix.wav"

    def at(seconds: float, **kw: Any) -> float:
        a = clip("a", "sfx", assetId="s", **kw)
        t = timeline(a)
        t["tracks"].append({"id": "sfx", "type": "sfx"})
        compositor.mix(st, t, [a], out)
        raw = ffmpeg("-i", str(out), "-f", "f32le", "-ac", "1", "pipe:1")
        return float(np.frombuffer(raw, np.float32)[round(seconds * 48000)])

    assert at(0.3) == pytest.approx(0.3, abs=0.002) and at(0.5) == 0
    assert at(0.5, extend="loop") == pytest.approx(0.1, abs=0.002)
    assert at(0.1, sourceIn=5) == pytest.approx(0.3, abs=0.002)
    assert at(0.3, speed=2) == 0
