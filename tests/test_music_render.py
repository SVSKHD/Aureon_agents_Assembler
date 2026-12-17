"""Render plans (argv), real FFmpeg renders checked with FFprobe, cancel, and signed URLs."""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.music import jobs, media, render, storage
from app.music.contracts import RenderError
from app.schemas.music import RenderIn

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"
)

SMALL = {"width": 320, "height": 568, "fps": 30, "duration_seconds": 2, "preset": "ultrafast"}
IMG = "https://img.example.com/a.png"
TRACK = "6f1c2b9e-0000-4000-8000-000000000001"


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@pytest.fixture
def work(settings: Settings) -> Path:
    storage.ensure_dirs(settings)
    d = storage.render_job_dir(settings, uuid.uuid4())
    d.mkdir(parents=True)
    return d


@pytest.fixture
def media_files(work: Path, settings: Settings) -> dict[str, Path]:
    """Extension-less inputs like the worker writes, plus library-side music."""
    out: dict[str, Path] = {}
    for n, colour in enumerate(("red", "green", "blue")):
        p = work / f"input-{n}"
        _ff("-f", "lavfi", "-i", f"color=c={colour}:s=640x480", "-frames:v", "1", "-f", "image2",
            "-c:v", "png", str(p))  # fmt: skip
        out[f"img{n}"] = p
    vid = work / "input-video"
    _ff("-f", "lavfi", "-i", "testsrc=size=480x360:rate=25:duration=1.5",
        "-f", "lavfi", "-i", "sine=frequency=300:duration=1.5",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", "-f", "mp4", str(vid))  # fmt: skip
    out["video"] = vid
    lib = storage.library_dir(settings) / "ab"
    lib.mkdir(parents=True, exist_ok=True)
    song = lib / ("ab" + "0" * 62 + ".wav")
    _ff("-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-ac", "2", str(song))
    out["music"] = song
    short = lib / ("ab" + "1" * 62 + ".wav")
    _ff("-f", "lavfi", "-i", "sine=frequency=660:duration=1", "-ac", "2", str(short))
    out["short"] = short
    return out


def spec(mode: str, *, music: dict[str, Any] | None = None, **kw: Any) -> RenderIn:
    body: dict[str, Any] = {"idempotency_key": "test-key-0001", "mode": mode, "output": SMALL}
    if mode == "image":
        body["images"] = [{"url": IMG}]
    elif mode == "slideshow":
        body["images"] = [{"url": IMG}, {"url": IMG, "duration_seconds": 0.5}, {"url": IMG}]
    else:
        body["video"] = {"url": "https://img.example.com/v.mp4"}
    if music is not None:
        body["music"] = {"track_id": TRACK, **music}
    body.update(kw)
    return RenderIn.model_validate(body)


def _guarded(argv: list[str]) -> bool:
    """Every -i has -protocol_whitelist file,pipe since the previous -i."""
    last = 0
    for i, a in enumerate(argv):
        if a == "-i":
            window = argv[last:i]
            if "-protocol_whitelist" not in window:
                return False
            j = window.index("-protocol_whitelist")
            if window[j + 1] != "file,pipe":
                return False
            last = i
    return True


def _plan(settings: Settings, s: RenderIn, work: Path, f: dict[str, Path], **kw: Any):  # type: ignore[no-untyped-def]
    inputs = {"image": [f["img0"]], "slideshow": [f["img0"], f["img1"], f["img2"]]}.get(
        s.mode, [f.get("video")]
    )
    music = kw.pop("music", f["music"] if s.music else None)
    return render.build_plan(
        settings,
        s,
        work_dir=work,
        inputs=inputs,  # type: ignore[arg-type]
        music=music,
        music_start_s=kw.pop("start", 0.0),
        music_duration_s=kw.pop("music_duration_s", 8.0),
        **kw,
    )


# --- argv ------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["image", "slideshow", "video"])
def test_argv_flags(
    settings: Settings, work: Path, media_files: dict[str, Path], mode: str
) -> None:
    s = spec(mode, music={"volume": 0.8})
    plan = _plan(settings, s, work, media_files, source_has_audio=True)
    argv = plan.argv
    assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
    assert argv[0] == settings.MUSIC_FFMPEG_PATH
    assert argv[1:9] == list(render.GLOBAL_FLAGS)
    assert argv[9:11] == ["-filter_complex_threads", str(settings.MUSIC_RENDER_THREADS)]
    assert _guarded(argv)
    joined = " ".join(argv)
    for flag in (
        "-c:v libx264", "-profile:v high", "-pix_fmt yuv420p", "-r 30", "-g 60",
        "-c:a aac", "-profile:a aac_low", "-b:a 128k", "-ar 48000", "-ac 2",
        "-movflags +faststart", "-map_metadata -1", "-map [vout]", "-map [aout]",
        f"-threads {settings.MUSIC_RENDER_THREADS}", "-preset ultrafast", "-crf 23",
    ):  # fmt: skip
        assert flag in joined, flag
    fc = argv[argv.index("-filter_complex") + 1]
    assert "force_original_aspect_ratio=increase,crop=320:568" in fc
    assert "setsar=1" in fc and "fps=30" in fc and "format=yuv420p" in fc
    assert "volume=0.8" in fc and "aresample=48000" in fc and "afade=t=in" in fc
    assert argv[-1] == f"file:{work.resolve() / 'output.mp4'}"
    assert plan.output == work.resolve() / "output.mp4"
    if mode == "slideshow":
        assert "concat=n=3:v=1:a=0" in fc
        assert argv.count("-loop") == 3
    if mode == "video":
        assert "-stream_loop" in argv
    # A track longer than the output from `start` is not looped.
    music_i = argv.index(f"file:{media_files['music']}")
    assert "-stream_loop" not in argv[music_i - 6 : music_i]
    assert argv[music_i - 3 : music_i] == ["-ss", "0", "-i"]


def test_slide_durations_split() -> None:
    s = spec("slideshow")
    assert render.slide_durations(s) == [0.75, 0.5, 0.75]


def test_contain_mix_and_loop(settings: Settings, work: Path, media_files: dict[str, Path]) -> None:
    s = spec(
        "video",
        music={"mix_with_source": True, "source_volume": 0.5, "loop": True},
        output={**SMALL, "fit": "contain", "background": "#112233"},
    )
    plan = _plan(settings, s, work, media_files, music_duration_s=1.0, source_has_audio=True)
    fc = plan.argv[plan.argv.index("-filter_complex") + 1]
    assert "force_original_aspect_ratio=decrease,pad=320:568" in fc and "color=0x112233" in fc
    assert "amix=inputs=2:duration=first:dropout_transition=0:normalize=0" in fc
    assert "alimiter=limit=0.95" in fc and "volume=0.5" in fc
    music_i = plan.argv.index(f"file:{media_files['music']}")
    assert "-stream_loop" in plan.argv[music_i - 6 : music_i]


def test_silent_has_no_audio(settings: Settings, work: Path, media_files: dict[str, Path]) -> None:
    plan = _plan(settings, spec("image"), work, media_files)
    assert "-an" in plan.argv
    assert "[aout]" not in plan.argv and "-c:a" not in plan.argv
    assert all("aac" not in a for a in plan.argv)


def test_paths_outside_roots_refused(
    settings: Settings, work: Path, media_files: dict[str, Path], tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere.png"
    shutil.copy(media_files["img0"], outside)
    with pytest.raises(RenderError) as e:
        render.build_plan(settings, spec("image"), work_dir=work, inputs=[outside], music=None,
                          music_start_s=0, music_duration_s=None)  # fmt: skip
    assert e.value.code == "bad_path"
    with pytest.raises(RenderError) as e:
        render.build_plan(settings, spec("image"), work_dir=work, inputs=[Path("input-0")],
                          music=None, music_start_s=0, music_duration_s=None)  # fmt: skip
    assert e.value.code == "bad_path"
    sneaky = work / ".." / ".." / ".." / "elsewhere.png"
    with pytest.raises(RenderError):
        render.build_plan(settings, spec("image"), work_dir=work, inputs=[sneaky], music=None,
                          music_start_s=0, music_duration_s=None)  # fmt: skip
    with pytest.raises(RenderError) as e:
        render.build_plan(settings, spec("image", music={}), work_dir=work,
                          inputs=[media_files["img0"]], music=outside, music_start_s=0,
                          music_duration_s=None)  # fmt: skip
    assert e.value.code == "bad_path"


def test_progress_percent() -> None:
    assert render.progress_percent({"out_time_us": "1000000"}, 2.0) == 50
    assert render.progress_percent({"out_time_ms": "3000000"}, 2.0) == 99
    assert render.progress_percent({"out_time_us": "N/A"}, 2.0) is None
    assert render.progress_percent({"progress": "end"}, 2.0) is None


# --- real renders ----------------------------------------------------------------------------


async def _render(settings: Settings, plan: render.RenderPlan, s: RenderIn) -> list[str]:
    seen: list[int] = []
    await render.execute(settings, plan, on_progress=seen.append, cancel=asyncio.Event())
    assert all(0 <= p <= 99 for p in seen)
    probe = await media.probe(settings, plan.output)
    return render.validate_output(probe, s)


@pytest.mark.parametrize(
    ("mode", "music", "extra"),
    [
        ("image", {"volume": 0.7, "fade_in_seconds": 0.3, "fade_out_seconds": 0.5}, {}),
        ("slideshow", {}, {}),
        ("video", {"mix_with_source": True, "source_volume": 0.6}, {"source_has_audio": True}),
        ("image", None, {}),
        ("video", None, {}),
        ("image", {"loop": True}, {"music": "short", "music_duration_s": 1.0}),
        ("image", {"start_seconds": 7.5, "loop": False}, {"start": 7.5}),
    ],
)
async def test_real_render(
    settings: Settings,
    work: Path,
    media_files: dict[str, Path],
    mode: str,
    music: dict[str, Any] | None,
    extra: dict[str, Any],
) -> None:
    s = spec(mode, music=music)
    if "music" in extra:
        extra = {**extra, "music": media_files[extra["music"]]}
    if mode == "image" and music is None:
        s = spec(mode, music=None, output={**SMALL, "fit": "contain", "background": "white"})
    plan = _plan(settings, s, work, media_files, **extra)
    assert await _render(settings, plan, s) == []


async def test_default_spec_full_size(
    settings: Settings, work: Path, media_files: dict[str, Path]
) -> None:
    body = {
        "idempotency_key": "default-0001",
        "mode": "image",
        "images": [{"url": IMG}],
        "music": {"track_id": str(uuid.uuid4())},
    }
    s = RenderIn.model_validate(body)
    assert (s.output.width, s.output.height, s.output.fps, s.output.duration_seconds) == (
        1080, 1920, 30, 10.0,
    )  # fmt: skip
    plan = _plan(settings, s, work, media_files)
    # Keep the test quick: same plan, fastest preset.
    plan.argv[plan.argv.index("-preset") + 1] = "ultrafast"
    assert await _render(settings, plan, s) == []
    probe = await media.probe(settings, plan.output)
    assert probe.video is not None and probe.video.codec_name == "h264"
    assert probe.audio is not None and probe.audio.sample_rate == 48000
    assert probe.faststart


async def test_validate_output_catches_problems(
    settings: Settings, work: Path, media_files: dict[str, Path]
) -> None:
    s = spec("image", music={})
    plan = _plan(settings, s, work, media_files)
    assert await _render(settings, plan, s) == []
    probe = await media.probe(settings, plan.output)
    bigger = spec("image", music={}, output={**SMALL, "width": 480, "height": 854})
    assert any("size 320x568" in p for p in render.validate_output(probe, bigger))
    silent = spec("image")
    assert any("unexpected audio" in p for p in render.validate_output(probe, silent))
    longer = spec("image", music={}, output={**SMALL, "duration_seconds": 5})
    assert any("duration" in p for p in render.validate_output(probe, longer))
    # A real MP4 written without +faststart.
    slow = work / "slow.mp4"
    _ff("-i", str(plan.output), "-c", "copy", "-f", "mp4", str(slow))
    slow_probe = await media.probe(settings, slow)
    assert not slow_probe.faststart
    assert any("fast start" in p for p in render.validate_output(slow_probe, s))
    fake = dataclasses.replace(probe, format_name="matroska,webm")
    assert any("not mp4" in p for p in render.validate_output(fake, s))


async def test_cancel_stops_ffmpeg(
    settings: Settings, work: Path, media_files: dict[str, Path]
) -> None:
    s = spec("image", music={}, output={**SMALL, "duration_seconds": 300, "preset": "medium",
                                         "width": 1920, "height": 1080})  # fmt: skip
    plan = _plan(settings, s, work, media_files)
    cancel = asyncio.Event()
    asyncio.get_running_loop().call_later(0.5, cancel.set)
    started = time.monotonic()
    with pytest.raises(RenderError) as e:
        await render.execute(settings, plan, on_progress=lambda _p: None, cancel=cancel)
    assert e.value.code == "cancelled"
    assert time.monotonic() - started < 10


async def test_timeout_is_retryable(
    settings: Settings, work: Path, media_files: dict[str, Path]
) -> None:
    s = spec("image", music={}, output={**SMALL, "duration_seconds": 300, "preset": "medium",
                                         "width": 1920, "height": 1080})  # fmt: skip
    plan = _plan(settings, s, work, media_files)
    with pytest.raises(RenderError) as e:
        await render.execute(
            settings, plan, on_progress=lambda _p: None, cancel=asyncio.Event(), timeout_s=0.5
        )
    assert e.value.code == "tool_timeout" and e.value.retryable


# --- signed URLs -----------------------------------------------------------------------------


def test_sign_verify(settings: Settings) -> None:
    job = uuid.uuid4()
    now = 1_700_000_000
    exp = now + 600
    sig = jobs.sign(settings, job, exp)
    assert "=" not in sig and "+" not in sig and "/" not in sig
    assert jobs.verify(settings, job, exp, sig, now=now)
    assert not jobs.verify(settings, job, exp + 1, sig, now=now)  # tampered expiry
    assert not jobs.verify(settings, uuid.uuid4(), exp, sig, now=now)  # other job
    assert not jobs.verify(settings, job, exp, sig[:-1] + ("A" if sig[-1] != "A" else "B"), now=now)
    assert not jobs.verify(settings, job, exp, sig, now=exp + 1)  # expired
    other = settings.model_copy(update={"SECRET_KEY": type(settings.SECRET_KEY)("u" * 40)})
    assert not jobs.verify(other, job, exp, sig, now=now)


def test_request_digest_canonical() -> None:
    a = spec("image", music={"volume": 0.5})
    b = RenderIn.model_validate(a.model_dump(mode="json"))
    assert jobs.request_digest(a) == jobs.request_digest(b)
    c = spec("image", music={"volume": 0.6})
    assert jobs.request_digest(a) != jobs.request_digest(c)
