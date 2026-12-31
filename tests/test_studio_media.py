"""Studio's FFmpeg commands on real files: the frames that come out are the ones asked for."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.studio import media, overview, renders
from app.studio.errors import StudioError
from app.studio.run import Cancelled

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"
)
W, H = 64, 112


def ffmpeg(*args: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True
    ).stdout


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """100 frames at 25 fps; frame n has the brightness 16 + 2n. B-frames and rare key frames,
    as real exports have them."""
    out = tmp_path_factory.mktemp("media") / "source.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", f"color=black:s={W}x{H}:r=25:d=4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
        "-vf", "format=yuv420p,geq=lum='16+2*N':cb=128:cr=128", "-frames:v", "100",
        "-c:v", "libx264", "-crf", "12", "-g", "80", "-bf", "3", "-c:a", "aac", str(out),
    )  # fmt: skip
    return out


def frame_numbers(path: Path) -> list[int]:
    raw = ffmpeg(
        "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "rawvideo",
        "-pix_fmt", "yuv420p", "pipe:1",
    )  # fmt: skip
    size = W * H * 3 // 2
    middle = W * (H // 2) + W // 2
    return [round((raw[i + middle] - 16) / 2) for i in range(0, len(raw), size)]


@pytest.mark.parametrize(
    ("name", "media_type", "codec"),
    [
        ("cover.jpg", "image/jpeg", "mjpeg"),
        ("cover.JPEG", "image/jpeg", "mjpeg"),
        ("frame-%03d.jpg", "image/jpeg", "mjpeg"),
        ("cover.png", "image/png", "png"),
        ("cover.webp", "image/webp", "webp"),
    ],
)
def test_facts_of_a_picture(
    settings: Settings, tmp_path: Path, name: str, media_type: str, codec: str
) -> None:
    made = tmp_path / f"made.{codec if codec != 'mjpeg' else 'jpg'}"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=1080x1920", "-frames:v", "1", str(made))
    made.rename(tmp_path / name)
    facts = asyncio.run(media.MediaTools(settings).probe(tmp_path / name, media_type))
    assert facts == {"kind": "image", "width": 1080, "height": 1920, "codec": codec}


def test_a_jpeg_has_to_be_one(settings: Settings, tmp_path: Path) -> None:
    ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(tmp_path / "a.png"))
    (tmp_path / "a.png").rename(tmp_path / "picture.jpg")
    (tmp_path / "text.jpg").write_text("not a picture")
    for name in ("picture.jpg", "text.jpg"):
        with pytest.raises(StudioError) as caught:
            asyncio.run(media.MediaTools(settings).probe(tmp_path / name, "image/jpeg"))
        assert caught.value.code == "unreadable_media"


def test_facts_of_a_video(settings: Settings, source: Path) -> None:
    facts = asyncio.run(media.MediaTools(settings).probe(source, "video/mp4"))
    assert facts["frames"] == 100 and facts["fps"] == "25" and facts["constantRate"] is True
    assert (facts["width"], facts["height"], facts["codec"]) == (W, H, "h264")
    assert facts["seconds"] == pytest.approx(4, abs=0.01) and facts["audio"] == "aac"
    assert frame_numbers(source) == list(range(100))


def test_a_variable_frame_rate_is_recognised(
    settings: Settings, source: Path, tmp_path: Path
) -> None:
    out = tmp_path / "vfr.mp4"
    ffmpeg("-i", str(source), "-an", "-vf", "setpts=PTS+gt(N\\,50)*N*0.02/TB",
           "-fps_mode", "vfr", str(out))  # fmt: skip
    facts = asyncio.run(media.MediaTools(settings).probe(out, "video/mp4"))
    assert facts["constantRate"] is False


def test_other_files_are_refused(settings: Settings, source: Path, tmp_path: Path) -> None:
    tools = media.MediaTools(settings)
    text = tmp_path / "a.mp4"
    text.write_text("not a video")
    listing = tmp_path / "b.mp4"
    listing.write_text(media.list_file([source]))
    silent = tmp_path / "c.mp3"
    ffmpeg("-i", str(source), "-an", "-c", "copy", "-f", "mp4", str(silent))
    for path, kind in ((text, "video/mp4"), (listing, "video/mp4"), (silent, "audio/mpeg")):
        with pytest.raises(StudioError) as exc:
            asyncio.run(tools.probe(path, kind))
        assert exc.value.code == "unreadable_media", path.name


async def _run(settings: Settings, argv: list[str], cwd: Path, **kw: Any) -> None:
    await media.MediaTools(settings).run(
        argv, cwd=cwd, timeout_s=60, stop=kw.pop("stop", asyncio.Event()), **kw
    )


@pytest.mark.parametrize("segments", [[(0, 40), (55, 100)], [(1, 2)], [(33, 34), (7, 61), (0, 3)]])
async def test_an_export_has_exactly_the_kept_frames(
    settings: Settings, source: Path, tmp_path: Path, segments: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(renders, "PIECE_SECONDS", 1)  # pieces of 25 frames
    fps = Fraction(25)
    edit = {"sourceSha256": "0" * 64, "fps": "25", "segments": segments}
    pieces, shares = [], []
    for i, p in enumerate(renders.cut_parts(edit)):
        out = tmp_path / f"p{i}.mp4"
        await _run(
            settings,
            media.picture_args(source, out, start=p.start, frames=p.frames, fps=fps, threads=2),
            tmp_path, seconds=p.frames / 25, on_part=shares.append,
        )  # fmt: skip
        assert frame_numbers(out) == list(range(p.start, p.start + p.frames))
        pieces.append(out)
    listing, out = tmp_path / "list.txt", tmp_path / "export.mp4"
    listing.write_text(media.list_file(pieces))
    await _run(
        settings,
        media.join_args(
            listing, out, fps=fps, threads=2, sound=source, cut=media.cut_sound(segments, fps)
        ),
        tmp_path,
    )
    want = [n for a, b in segments for n in range(a, b)]
    assert frame_numbers(out) == want
    facts = await media.MediaTools(settings).probe(out, "video/mp4")
    got = {k: facts[k] for k in ("frames", "fps", "constantRate", "faststart")}
    assert got == {"frames": len(want), "fps": "25", "constantRate": True, "faststart": True}
    assert facts["seconds"] == pytest.approx(len(want) / 25, abs=0.001)
    assert facts["audio"] == "aac" and facts["sampleRate"] == 48_000
    assert b"elst" not in out.read_bytes()  # Meta: no edit lists
    assert shares and max(shares) <= 1


async def test_a_delivered_sound_is_made_as_long_as_the_picture(
    settings: Settings, source: Path, tmp_path: Path
) -> None:
    sound, picture = tmp_path / "s.mp4", tmp_path / "p.mp4"
    await _run(settings, media.sound_args(source, sound, seconds=2.4, threads=1), tmp_path)
    await _run(
        settings,
        media.picture_args(source, picture, start=0, frames=60, fps=Fraction(25), threads=1),
        tmp_path,
    )
    listing, out = tmp_path / "list.txt", tmp_path / "o.mp4"
    listing.write_text(media.list_file([picture]))
    await _run(
        settings, media.join_args(listing, out, fps=Fraction(25), threads=1, sound=sound), tmp_path
    )
    tools = media.MediaTools(settings)
    assert (await tools.probe(sound, "audio/mp4"))["seconds"] == pytest.approx(2.4, abs=0.05)
    facts = await tools.probe(out, "video/mp4")
    assert (facts["frames"], facts["audio"]) == (60, "aac")


def _sound_starts(path: Path) -> float:
    """The second at which the sound becomes loud."""
    raw = ffmpeg("-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
    levels = memoryview(raw).cast("h")
    top = max(levels)
    return next(i for i, v in enumerate(levels) if v > top / 2) / 48_000


async def test_picture_and_sound_stay_in_step(settings: Settings, tmp_path: Path) -> None:
    """Silence, then a tone from second 1. Both ways to join must keep it there."""
    src, picture = tmp_path / "src.mp4", tmp_path / "p.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", f"color=black:s={W}x{H}:r=25:d=2",
        "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
        "-af", "volume=0:enable='lt(t,1)'", "-c:v", "libx264", "-c:a", "aac", str(src),
    )  # fmt: skip
    fps, listing, mix = Fraction(25), tmp_path / "l.txt", tmp_path / "mix.mp4"
    await _run(
        settings, media.picture_args(src, picture, start=0, frames=50, fps=fps, threads=1), tmp_path
    )
    listing.write_text(media.list_file([picture]))
    await _run(settings, media.sound_args(src, mix, seconds=2, threads=1), tmp_path)
    for name, sound, cut, at in (
        ("whole", src, media.cut_sound([(0, 50)], fps), 1.0),
        ("cut", src, media.cut_sound([(20, 50), (0, 20)], fps), 0.2),
        ("delivered", mix, None, 1.0),
    ):
        out = tmp_path / f"{name}.mp4"
        await _run(
            settings, media.join_args(listing, out, fps=fps, threads=1, sound=sound, cut=cut),
            tmp_path,
        )  # fmt: skip
        assert _sound_starts(out) == pytest.approx(at, abs=0.005), name
        facts = await media.MediaTools(settings).probe(out, "video/mp4")
        assert (facts["frames"], facts["constantRate"]) == (50, True), name


async def test_a_proxy_keeps_the_frame_numbers(
    settings: Settings, source: Path, tmp_path: Path
) -> None:
    out = tmp_path / "proxy.mp4"
    await _run(
        settings, media.proxy_args(source, out, fps=Fraction(25), threads=2), tmp_path, seconds=4
    )
    facts = await media.MediaTools(settings).probe(out, "video/mp4")
    assert (facts["width"], facts["height"], facts["frames"]) == (W, H, 100)  # never enlarged
    got = frame_numbers(out)
    assert all(abs(a - b) <= 1 for a, b in zip(got, range(100), strict=True))


async def test_a_large_video_gets_a_540_pixel_proxy(settings: Settings, tmp_path: Path) -> None:
    for w, h, want in ((1080, 1920, (540, 960)), (1280, 720, (960, 540))):
        src, out = tmp_path / f"{w}.mp4", tmp_path / f"{w}-proxy.mp4"
        ffmpeg("-f", "lavfi", "-i", f"color=red:s={w}x{h}:r=30000/1001:d=0.3", str(src))
        fps = Fraction(30000, 1001)
        await _run(settings, media.proxy_args(src, out, fps=fps, threads=2), tmp_path)
        facts = await media.MediaTools(settings).probe(out, "video/mp4")
        assert (facts["width"], facts["height"]) == want and facts["fps"] == "30000/1001"
        assert facts["audio"] is None


async def test_a_proxy_has_the_normal_range(settings: Settings, tmp_path: Path) -> None:
    """A browser takes full range for normal when the primaries are not named: too much contrast."""
    src, out = tmp_path / "full.mp4", tmp_path / "proxy.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=0x404040:s=320x240:r=25:d=0.2",
           "-vf", "scale=out_range=pc,format=yuv420p", "-color_range", "pc", str(src))  # fmt: skip
    tools = media.MediaTools(settings)
    assert (await tools.probe(src, "video/mp4"))["pixelFormat"] == "yuvj420p"
    await _run(settings, media.proxy_args(src, out, fps=Fraction(25), threads=1), tmp_path)
    assert (await tools.probe(out, "video/mp4"))["pixelFormat"] == "yuv420p"
    raw = tmp_path / "y.raw"
    ffmpeg("-i", str(out), "-vf", "extractplanes=y", "-frames:v", "1", "-f", "rawvideo", str(raw))
    assert abs(raw.read_bytes()[0] - 71) <= 1  # 64 of 255 is 71 between 16 and 235


@pytest.mark.parametrize("codec", ["h264", "hevc"])
async def test_a_version_keeps_every_frame_and_the_sound_in_step(
    settings: Settings, source: Path, tmp_path: Path, codec: str
) -> None:
    out, tone = tmp_path / "v.mp4", tmp_path / "tone.mp4"

    def args(src: Path, side: int, quality: str = "high") -> list[str]:
        return media.version_args(
            src, out, side=side, quality=quality, codec=codec, fps=Fraction(25), constant=True,
            copy_sound=True, threads=1,
        )  # fmt: skip

    await _run(settings, args(source, W), tmp_path, seconds=4)
    facts = await media.MediaTools(settings).probe(out, "video/mp4")
    assert (facts["codec"], facts["width"], facts["height"], facts["frames"]) == (codec, W, H, 100)
    assert facts["constantRate"] and facts["faststart"] and facts["audio"] == "aac"
    got = frame_numbers(out)
    assert all(abs(a - b) <= 1 for a, b in zip(got, range(100), strict=True))
    tag = b"hvc1" if codec == "hevc" else b"avc1"  # what Apple's players look for
    assert tag in out.read_bytes()
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=s=720x1280:r=25:d=2",
        "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=2",
        "-af", "volume=0:enable='lt(t,1)'", "-c:v", "libx264", "-c:a", "aac", str(tone),
    )  # fmt: skip
    sizes = []
    for quality in ("high", "small"):
        await _run(settings, args(tone, 480, quality), tmp_path)
        facts = await media.MediaTools(settings).probe(out, "video/mp4")
        assert (facts["width"], facts["height"], facts["frames"]) == (480, 854, 50)
        assert _sound_starts(out) == pytest.approx(1.0, abs=0.005)
        sizes.append(out.stat().st_size)
    assert sizes[1] < sizes[0]


async def test_a_stop_ends_ffmpeg_and_a_failure_names_itself(
    settings: Settings, source: Path, tmp_path: Path
) -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.3, stop.set)
    slow = ["-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=s=64x64:d=60", "-f", "null", "-"]
    with pytest.raises(Cancelled):
        await asyncio.wait_for(_run(settings, slow, tmp_path, stop=stop), 10)
    with pytest.raises(StudioError) as exc:
        await _run(
            settings, ["-v", "error", "-i", "file:/nothing.mp4", "-f", "null", "-"], tmp_path
        )
    assert exc.value.code == "render_failed"


def test_the_small_pictures_show_the_whole_video(
    settings: Settings, source: Path, tmp_path: Path
) -> None:
    """Every half second one picture, in order, and none is missing at the end."""
    out = tmp_path / "strip.jpg"
    argv = media.strip_args(
        source, out, every=0.5, tiles=8, columns=5, rows=2, width=56, height=96, threads=1
    )
    ffmpeg(*argv[argv.index("-y") + 1 :])
    raw = ffmpeg("-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1")
    assert len(raw) == 280 * 192
    seen = [raw[(n // 5 * 96 + 48) * 280 + n % 5 * 56 + 28] for n in range(8)]
    # The source gets brighter with every frame.
    assert seen == sorted(seen) and len(set(seen)) == 8


def test_each_small_picture_shows_its_own_time(tmp_path: Path) -> None:
    """Not the middle of its step; and a video of one frame has a picture too."""
    src, out = tmp_path / "steps.mp4", tmp_path / "s.jpg"
    # Brighter with every second: 0, 20, 40 ...
    ffmpeg("-f", "lavfi", "-i", "color=black:s=64x64:r=10:d=10,format=gray,geq=lum='20*floor(T)'",
           "-c:v", "libx264", "-qp", "0", str(src))  # fmt: skip

    def tiles(video: Path, every: float, n: int) -> list[int]:
        argv = media.strip_args(
            video, out, every=every, tiles=n, columns=n, rows=1, width=64, height=64, threads=1
        )
        ffmpeg(*argv[argv.index("-y") + 1 :])
        raw = ffmpeg("-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1")
        return [round(raw[32 * 64 * n + 64 * i + 32] / 20) for i in range(n)]

    assert tiles(src, 2, 5) == [0, 2, 4, 6, 8]
    one = tmp_path / "one.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=white:s=64x64:r=30", "-frames:v", "1", str(one))
    out.unlink()
    assert tiles(one, 0.5, 1)[0] > 10


def test_a_late_sound_is_silent_until_it_starts(tmp_path: Path) -> None:
    src, out = tmp_path / "late.mkv", tmp_path / "sound.pcm"
    ffmpeg("-f", "lavfi", "-i", "color=black:s=64x64:r=10:d=4", "-itsoffset", "2", "-f", "lavfi",
           "-i", "sine=1000:d=1", "-c:a", "pcm_s16le", str(src))  # fmt: skip
    argv = media.pcm_args(src, out, rate=8000, seconds=4.0, threads=1)
    ffmpeg(*argv[argv.index("-y") + 1 :])
    loud = [i / 100 for i, v in enumerate(overview.peaks(out, 400)) if v > 5]
    assert 1.95 < loud[0] < 2.05 and 2.9 < loud[-1] < 3.1


def test_the_sound_becomes_plain_samples(settings: Settings, source: Path, tmp_path: Path) -> None:
    out = tmp_path / "sound.pcm"
    argv = media.pcm_args(source, out, rate=8000, seconds=3.0, threads=1)
    ffmpeg(*argv[argv.index("-y") + 1 :])
    assert out.stat().st_size == 2 * 8000 * 3
