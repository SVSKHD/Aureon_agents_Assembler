"""app/music/media.py: sniffing, sandboxed tool runs, probing and validation (real FFmpeg)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from app.core.config import Settings
from app.music import media
from app.music.contracts import MediaError

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def ff(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
        timeout=60,
    )


@pytest.fixture(scope="module")
def files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("media")
    out = {
        "wav": d / "tone.wav",
        "mp3": d / "tone.mp3",
        "flac": d / "tone.flac",
        "m4a": d / "tone.m4a",
        "short": d / "short.mp3",
        "png": d / "pic.png",
        "jpeg": d / "pic.jpg",
        "mp4": d / "clip.mp4",
        "cover": d / "cover.mp3",
    }
    sine = ["-f", "lavfi", "-i", "sine=frequency=440:duration=8"]
    ff(*sine, str(out["wav"]))
    ff(*sine, "-c:a", "libmp3lame", "-b:a", "128k", str(out["mp3"]))
    ff(*sine, str(out["flac"]))
    ff(*sine, "-c:a", "aac", str(out["m4a"]))
    ff("-f", "lavfi", "-i", "sine=duration=2", str(out["short"]))
    ff("-f", "lavfi", "-i", "color=c=blue:s=320x240", "-frames:v", "1", str(out["png"]))
    ff("-f", "lavfi", "-i", "color=c=red:s=320x240", "-frames:v", "1", str(out["jpeg"]))
    ff(
        "-f", "lavfi", "-i", "color=c=green:s=320x240:d=6",
        "-f", "lavfi", "-i", "sine=duration=6",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-movflags", "+faststart", str(out["mp4"]),
    )  # fmt: skip
    ff(
        *sine, "-i", str(out["png"]), "-map", "0:a", "-map", "1:v",
        "-c:a", "libmp3lame", "-c:v", "png", "-disposition:v", "attached_pic",
        str(out["cover"]),
    )  # fmt: skip
    return out


# --- sniff -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (b"ID3\x04\x00" + b"\x00" * 20, "mp3"),
        (b"\xff\xfb\x90\x64" + b"\x00" * 20, "mp3"),
        (b"\xff\xf1\x50\x80" + b"\x00" * 20, None),  # AAC ADTS, not MP3
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "wav"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "webp"),
        (b"RIFF\x24\x00\x00\x00AVI LIST", None),
        (b"fLaC\x00\x00\x00\x22", "flac"),
        (b"OggS\x00\x02" + b"\x00" * 20, "ogg"),
        (b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00", "m4a"),
        (b"\x00\x00\x00\x20ftypM4B \x00\x00\x00\x00", "m4a"),
        (b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00", "mov"),
        (b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00", "mp4"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", "webm"),
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR", "png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "jpeg"),
        (b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg">', None),
        (b"<!DOCTYPE html><html><body>", None),
        (b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd", None),
        (b"hello world, just text", None),
        (b"", None),
        (b"ID", None),
    ],
)
def test_sniff(head: bytes, kind: str | None) -> None:
    assert media.sniff(head) == kind


def test_sniff_real_files(files: dict[str, Path]) -> None:
    want = {"wav": "wav", "mp3": "mp3", "flac": "flac", "png": "png", "jpeg": "jpeg"}
    for key, kind in want.items():
        assert media.sniff(files[key].read_bytes()[:64]) == kind, key
    assert media.sniff(files["m4a"].read_bytes()[:64]) in ("m4a", "mp4")
    assert media.sniff(files["mp4"].read_bytes()[:64]) == "mp4"


def test_input_guard_and_file_arg(tmp_path: Path) -> None:
    assert media.INPUT_GUARD == ["-protocol_whitelist", "file,pipe"]
    args = media.safe_input_args(tmp_path / "-x.mp3", ("mp3",))
    assert args[:4] == ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mp3"]
    assert args[-2] == "-i" and args[-1].startswith("file:/")


# --- run_tool ------------------------------------------------------------------------------


def _sleeper(tmp_path: Path) -> tuple[list[str], Path]:
    """A tool that starts a grandchild and records both pids, then sleeps."""
    pids = tmp_path / "pids"
    code = (
        "import os,subprocess,sys,time;"
        "c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
        f"open({str(pids)!r},'w').write(f'{{os.getpid()}} {{c.pid}}');"
        "time.sleep(60)"
    )
    return [sys.executable, "-c", code], pids


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # A zombie still answers kill(0); it is dead for our purposes.
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def _read_pids(pids: Path) -> list[int]:
    text = pids.read_text() if pids.exists() else ""
    return [int(p) for p in text.split()]


async def _wait_pids(pids: Path) -> list[int]:
    for _ in range(200):
        if found := _read_pids(pids):
            return found
        await asyncio.sleep(0.05)
    raise AssertionError("tool did not start")


async def test_run_tool_timeout_kills_the_process_group(settings: Settings, tmp_path: Path) -> None:
    argv, pids = _sleeper(tmp_path)
    t0 = time.monotonic()
    with pytest.raises(MediaError) as ei:
        await media.run_tool(settings, argv, cwd=tmp_path, timeout_s=1.5)
    assert ei.value.code == "tool_timeout" and ei.value.retryable
    assert time.monotonic() - t0 < 10
    for pid in [int(p) for p in pids.read_text().split()]:
        for _ in range(50):
            if _gone(pid):
                break
            await asyncio.sleep(0.05)
        assert _gone(pid), pid


async def test_run_tool_cancel_event_kills(settings: Settings, tmp_path: Path) -> None:
    argv, pids = _sleeper(tmp_path)
    cancel = asyncio.Event()
    task = asyncio.create_task(
        media.run_tool(settings, argv, cwd=tmp_path, timeout_s=30, cancel=cancel)
    )
    procs = await _wait_pids(pids)
    cancel.set()
    with pytest.raises(MediaError) as ei:
        await asyncio.wait_for(task, 10)
    assert ei.value.code == "cancelled" and not ei.value.retryable
    await asyncio.sleep(0.2)
    assert all(_gone(p) for p in procs)


async def test_run_tool_task_cancellation_kills(settings: Settings, tmp_path: Path) -> None:
    argv, pids = _sleeper(tmp_path)
    task = asyncio.create_task(media.run_tool(settings, argv, cwd=tmp_path, timeout_s=30))
    procs = await _wait_pids(pids)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert all(_gone(p) for p in procs)


async def test_run_tool_failure_env_and_limits(settings: Settings, tmp_path: Path) -> None:
    code = (
        "import os,resource,sys;"
        "print(sorted(os.environ), file=sys.stderr);"
        "print(resource.getrlimit(resource.RLIMIT_CORE)[0],"
        " resource.getrlimit(resource.RLIMIT_AS)[0], file=sys.stderr);"
        "print(os.getpgid(0) == os.getpid(), file=sys.stderr);"
        "sys.exit(3)"
    )
    with pytest.raises(MediaError) as ei:
        await media.run_tool(settings, [sys.executable, "-c", code], cwd=tmp_path, timeout_s=20)
    assert ei.value.code == "tool_failed" and "exited with 3" in ei.value.message
    ok = await media.run_tool(
        settings,
        [sys.executable, "-c", code.replace("sys.exit(3)", "")],
        cwd=tmp_path,
        timeout_s=20,
    )
    assert ok.returncode == 0
    lines = ok.stderr_tail.splitlines()
    # python may add LC_CTYPE; MALLOC_ARENA_MAX bounds per-thread arenas under RLIMIT_AS.
    assert set(eval(lines[0])) <= {"PATH", "LANG", "LC_CTYPE", "MALLOC_ARENA_MAX"}
    core, aspace = (int(x) for x in lines[1].split())
    assert core == 0 and aspace == settings.MUSIC_FFMPEG_MEMORY_MB * 1024 * 1024
    assert lines[2] == "True"


async def test_run_tool_stderr_tail_is_bounded(settings: Settings, tmp_path: Path) -> None:
    code = "import sys; [sys.stderr.write('x'*99+'\\n') for _ in range(2000)]"
    r = await media.run_tool(settings, [sys.executable, "-c", code], cwd=tmp_path, timeout_s=20)
    assert 0 < len(r.stderr_tail) <= media.STDERR_TAIL_BYTES


async def test_run_tool_progress_blocks(
    settings: Settings, files: dict[str, Path], tmp_path: Path
) -> None:
    blocks: list[dict[str, str]] = []
    argv = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-progress", "pipe:1", "-nostats",
        *media.safe_input_args(files["wav"]),
        "-c:a", "libmp3lame", str(tmp_path / "o.mp3"),
    ]  # fmt: skip
    await media.run_tool(settings, argv, cwd=tmp_path, timeout_s=60, on_progress=blocks.append)
    assert blocks and blocks[-1]["progress"] == "end"
    assert "out_time_us" in blocks[-1] or "out_time_ms" in blocks[-1]


async def test_missing_tool(settings: Settings, tmp_path: Path) -> None:
    with pytest.raises(MediaError) as ei:
        await media.run_tool(settings, ["/nonexistent/ffmpeg"], cwd=tmp_path, timeout_s=5)
    assert ei.value.code == "tool_failed"


# --- probe ---------------------------------------------------------------------------------


async def test_probe_audio_video_image(settings: Settings, files: dict[str, Path]) -> None:
    wav = await media.probe(settings, files["wav"])
    assert "wav" in wav.format_name and 7.9 < wav.duration_s < 8.1
    assert wav.audio and wav.audio.sample_rate and wav.video is None
    mp3 = await media.probe(settings, files["mp3"])
    assert mp3.audio and mp3.audio.codec_name == "mp3"
    mp4 = await media.probe(settings, files["mp4"])
    assert mp4.video and mp4.video.width == 320 and mp4.video.height == 240
    assert mp4.video.fps == 25.0 and mp4.audio is not None
    assert mp4.faststart is True
    png = await media.probe(settings, files["png"])
    assert png.format_name == "png_pipe" and png.video and png.video.codec_name == "png"
    cover = await media.probe(settings, files["cover"])
    assert cover.video is None  # attached picture is not a real video stream
    assert any(s.attached_pic for s in cover.streams)


async def test_probe_failure(settings: Settings, tmp_path: Path) -> None:
    bad = tmp_path / "x.bin"
    bad.write_bytes(b"not media at all" * 10)
    with pytest.raises(MediaError) as ei:
        await media.probe(settings, bad)
    assert ei.value.code == "probe_failed"


def test_faststart_scan(tmp_path: Path) -> None:
    def atom(kind: bytes, payload: bytes = b"") -> bytes:
        return (8 + len(payload)).to_bytes(4, "big") + kind + payload

    fast = tmp_path / "fast.mp4"
    fast.write_bytes(atom(b"ftyp", b"isom") + atom(b"moov", b"x" * 20) + atom(b"mdat", b"y" * 50))
    slow = tmp_path / "slow.mp4"
    slow.write_bytes(atom(b"ftyp", b"isom") + atom(b"mdat", b"y" * 50) + atom(b"moov", b"x" * 20))
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"\x00\x00\x00\x02ftyp")
    assert media.mp4_faststart(fast) is True
    assert media.mp4_faststart(slow) is False
    assert media.mp4_faststart(bad) is False


# --- validate_audio ------------------------------------------------------------------------


@pytest.mark.parametrize(("key", "fmt"), [("wav", "wav"), ("mp3", "mp3"), ("flac", "flac")])
async def test_validate_audio_accepts(
    settings: Settings, files: dict[str, Path], key: str, fmt: str
) -> None:
    info = await media.validate_audio(settings, files[key])
    assert info.audio_format == fmt
    assert 7.9 < info.duration_s < 8.1 and info.channels == 1 and info.sample_rate >= 8000


async def test_validate_audio_m4a_and_cover_art(settings: Settings, files: dict[str, Path]) -> None:
    m4a = await media.validate_audio(settings, files["m4a"])
    assert m4a.audio_format == "m4a" and m4a.codec == "aac"
    cover = await media.validate_audio(settings, files["cover"])
    assert cover.audio_format == "mp3"


async def test_validate_audio_rejects(
    settings: Settings, files: dict[str, Path], tmp_path: Path
) -> None:
    png_as_mp3 = tmp_path / "song.mp3"
    png_as_mp3.write_bytes(files["png"].read_bytes())
    text = tmp_path / "notes.mp3"
    text.write_text("just some text pretending to be audio\n" * 20)
    playlist = tmp_path / "list.mp3"
    playlist.write_text(f"#EXTM3U\n#EXTINF:8,\n{files['mp3']}\n")
    for bad in (png_as_mp3, text, playlist, files["short"], files["mp4"]):
        with pytest.raises(MediaError) as ei:
            await media.validate_audio(settings, bad)
        assert ei.value.code == "invalid_audio", bad
    too_long = settings.model_copy(update={"MUSIC_MAX_TRACK_SECONDS": 6.0})
    with pytest.raises(MediaError, match="longer"):
        await media.validate_audio(too_long, files["wav"])


async def test_validate_audio_refuses_mismatched_contents(
    settings: Settings, files: dict[str, Path], tmp_path: Path
) -> None:
    # FLAC magic in front of MP3 data: sniff says flac, FFprobe cannot agree.
    forged = tmp_path / "forged.flac"
    forged.write_bytes(b"fLaC" + files["mp3"].read_bytes())
    with pytest.raises(MediaError) as ei:
        await media.validate_audio(settings, forged)
    assert ei.value.code == "invalid_audio"


# --- validate_image / validate_video -------------------------------------------------------


async def test_validate_image(settings: Settings, files: dict[str, Path], tmp_path: Path) -> None:
    assert (await media.validate_image(settings, files["png"])).video is not None
    assert (await media.validate_image(settings, files["jpeg"])).format_name == "jpeg_pipe"
    svg = tmp_path / "x.png"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
    html = tmp_path / "x.jpg"
    html.write_text("<html><body>hi</body></html>")
    for bad in (svg, html, files["mp3"], files["mp4"]):
        with pytest.raises(MediaError) as ei:
            await media.validate_image(settings, bad)
        assert ei.value.code == "invalid_image", bad
    huge = tmp_path / "huge.png"
    ff("-f", "lavfi", "-i", "color=c=blue:s=8200x16", "-frames:v", "1", str(huge))
    with pytest.raises(MediaError, match="dimensions"):
        await media.validate_image(settings, huge)


async def test_validate_video(settings: Settings, files: dict[str, Path], tmp_path: Path) -> None:
    p = await media.validate_video(settings, files["mp4"])
    assert p.video and p.video.width == 320
    for bad in (files["mp3"], files["png"], files["wav"]):
        with pytest.raises(MediaError) as ei:
            await media.validate_video(settings, bad)
        assert ei.value.code == "invalid_video", bad
    audio_only = tmp_path / "a.mp4"
    ff("-f", "lavfi", "-i", "sine=duration=3", "-c:a", "aac", str(audio_only))
    with pytest.raises(MediaError, match="no video"):
        await media.validate_video(settings, audio_only)


# --- decode / preview ----------------------------------------------------------------------


async def test_decode_pcm(settings: Settings, files: dict[str, Path]) -> None:
    pcm = await media.decode_pcm(settings, files["mp3"], sample_rate=8000)
    assert pcm.dtype == np.float32 and pcm.ndim == 1
    assert abs(pcm.shape[0] - 8 * 8000) < 8000 * 0.1
    assert float(np.max(np.abs(pcm))) <= 1.0 and float(np.max(np.abs(pcm))) > 0.05
    capped = await media.decode_pcm(settings, files["wav"], sample_rate=8000, max_seconds=2)
    assert abs(capped.shape[0] - 2 * 8000) <= 10


async def test_make_preview(settings: Settings, files: dict[str, Path], tmp_path: Path) -> None:
    dest = tmp_path / "previews" / "t.mp3"
    await media.make_preview(settings, files["flac"], dest)
    p = await media.probe(settings, dest)
    assert "mp3" in p.format_name and p.audio is not None
    assert p.audio.sample_rate == 44100 and p.audio.channels == 2
    assert p.audio.bit_rate and 90_000 <= p.audio.bit_rate <= 100_000
    assert [x.name for x in dest.parent.iterdir()] == ["t.mp3"]  # no temp file left
    info = await media.validate_audio(settings, dest)
    assert info.audio_format == "mp3"
