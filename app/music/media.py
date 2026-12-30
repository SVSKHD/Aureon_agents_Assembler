"""Sandboxed FFmpeg/FFprobe execution and media validation for Aureon Music (docs/46-music.md).

Safety rules:
- Tools run with `asyncio.create_subprocess_exec` (never a shell), a minimal environment
  ({PATH, LANG=C}), a work directory as cwd, their own session (process group), and rlimits set
  in the child before exec: address space (MUSIC_FFMPEG_MEMORY_MB), CPU time, file size, open
  files, no core dumps. On timeout, cancel or caller cancellation the whole group is SIGKILLed.
- Inputs are read with `INPUT_GUARD` (`-protocol_whitelist file,pipe`): no network protocols,
  so a crafted playlist cannot reach out. Validation here also passes a demuxer allowlist
  (`-format_whitelist`), so e.g. an HLS playlist renamed .mp3 is never parsed as a playlist.
  Callers building their own FFmpeg argv (render.py) put `INPUT_GUARD` before every `-i`.
- A file is accepted only when its magic bytes (`sniff`) and FFprobe agree on what it is.
  Extensions and client-supplied content types are never trusted. SVG/HTML/text never pass.
- Paths are passed as `file:<absolute path>` so a name can never be read as an option or a
  protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import resource
import signal
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt

from app.core.config import Settings
from app.music.contracts import (
    AudioFileInfo,
    MediaError,
    MediaProbe,
    StreamInfo,
    ToolResult,
)
from app.music.scopes import AUDIO_FORMATS

log = logging.getLogger(__name__)

# Put before every `-i` of an FFmpeg/FFprobe argv: local files and pipes only, no network.
INPUT_GUARD: list[str] = ["-protocol_whitelist", "file,pipe"]

# Demuxers this module lets FFprobe/FFmpeg use on uploaded or fetched files.
AUDIO_DEMUXERS = ("mp3", "wav", "flac", "ogg", "mov", "mp4", "m4a")
IMAGE_DEMUXERS = ("png_pipe", "jpeg_pipe", "webp_pipe")
VIDEO_DEMUXERS = ("mov", "mp4", "m4a", "3gp", "matroska", "webm")
# probe() accepts only these, so text, playlists or concat lists are never parsed.
MEDIA_DEMUXERS = tuple(dict.fromkeys((*AUDIO_DEMUXERS, *IMAGE_DEMUXERS, *VIDEO_DEMUXERS)))

IMAGE_FORMATS = ("png", "jpeg", "webp")
VIDEO_FORMATS = ("mp4", "mov", "webm")

MAX_IMAGE_PX = 8192
MAX_VIDEO_PX = 4096
MAX_VIDEO_SECONDS = 600.0
MIN_SAMPLE_RATE, MAX_SAMPLE_RATE = 8000, 192_000
MAX_CHANNELS = 8

STDERR_TAIL_BYTES = 4096
PROBE_TIMEOUT_S = 30.0
FILE_SIZE_LIMIT = 2 * 1024**3  # largest file a tool may write
OPEN_FILES_LIMIT = 256
CPU_MARGIN_S = 30
SNIFF_BYTES = 64
_MAX_ATOMS = 4096
_MAX_JSON_BYTES = 4 * 1024 * 1024

# FFprobe format_name families each sniffed type must match.
_PROBE_NAMES: dict[str, frozenset[str]] = {
    "mp3": frozenset({"mp3"}),
    "wav": frozenset({"wav"}),
    "flac": frozenset({"flac"}),
    "ogg": frozenset({"ogg"}),
    "m4a": frozenset({"mov", "mp4", "m4a"}),
    "mp4": frozenset({"mov", "mp4", "m4a"}),
    "mov": frozenset({"mov", "mp4", "m4a"}),
    "webm": frozenset({"matroska", "webm"}),
    "png": frozenset({"png_pipe"}),
    "jpeg": frozenset({"jpeg_pipe"}),
    "webp": frozenset({"webp_pipe"}),
}
_IMAGE_CODECS = {"png": "png", "jpeg": "mjpeg", "webp": "webp"}


def safe_input_args(path: Path, demuxers: tuple[str, ...] | None = None) -> list[str]:
    """`-protocol_whitelist file,pipe [-format_whitelist ...] -i file:<abs path>`."""
    args = list(INPUT_GUARD)
    if demuxers:
        args += ["-format_whitelist", ",".join(demuxers)]
    return [*args, "-i", file_arg(path)]


def file_arg(path: Path) -> str:
    """`file:<absolute path>`: never an option, never another protocol."""
    return "file:" + str(path.absolute())


# --- process execution -------------------------------------------------------------------


STACK_LIMIT = 2 * 1024 * 1024


def _child_env() -> dict[str, str]:
    # MALLOC_ARENA_MAX: glibc creates one malloc arena per thread; with FFmpeg's many filter
    # and decoder threads the reserved address space alone can exceed RLIMIT_AS and stall the
    # process instead of failing it (seen with 20-image slideshows at 1536 MiB).
    return {
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C",
        "MALLOC_ARENA_MAX": "2",
    }


def _limits(settings: Settings, timeout_s: float) -> list[tuple[int, int]]:
    cpu = int(timeout_s * max(settings.MUSIC_RENDER_THREADS, 1)) + CPU_MARGIN_S
    return [
        (resource.RLIMIT_AS, settings.MUSIC_FFMPEG_MEMORY_MB * 1024 * 1024),
        (resource.RLIMIT_CPU, cpu),
        (resource.RLIMIT_FSIZE, FILE_SIZE_LIMIT),
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, OPEN_FILES_LIMIT),
        # Each thread reserves its stack from RLIMIT_AS; 2 MiB is ample for FFmpeg threads.
        (resource.RLIMIT_STACK, STACK_LIMIT),
    ]


def _apply_limits(limits: list[tuple[int, int]]) -> None:  # runs in the child, before exec
    for which, want in limits:
        _soft, hard = resource.getrlimit(which)
        value = want if hard == resource.RLIM_INFINITY else min(want, hard)
        # CPU: SIGXCPU at the soft limit, SIGKILL a few seconds later at the hard one.
        new_hard = value + 5 if which == resource.RLIMIT_CPU else value
        if hard != resource.RLIM_INFINITY:
            new_hard = min(new_hard, hard)
        resource.setrlimit(which, (value, new_hard))


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


async def _read_tail(stream: asyncio.StreamReader, tail: deque[bytes]) -> None:
    size = 0
    while chunk := await stream.read(4096):
        tail.append(chunk)
        size += len(chunk)
        while size - len(tail[0]) >= STDERR_TAIL_BYTES and len(tail) > 1:
            size -= len(tail.popleft())


async def _read_progress(
    stream: asyncio.StreamReader, on_progress: Callable[[dict[str, str]], None] | None
) -> None:
    block: dict[str, str] = {}
    while line := await stream.readline():
        text = line.decode("utf-8", "replace").strip()
        key, sep, value = text.partition("=")
        if not sep or len(block) > 200:
            continue
        block[key.strip()] = value.strip()
        if key.strip() == "progress":  # "continue" or "end" closes a block
            if on_progress is not None:
                try:
                    on_progress(block)
                except Exception:
                    log.exception("music progress callback failed")
            block = {}


async def _read_capped(stream: asyncio.StreamReader, out: bytearray, cap: int) -> None:
    while chunk := await stream.read(65536):
        if len(out) + len(chunk) > cap:
            raise MediaError("tool_failed", "tool output exceeded its size limit")
        out += chunk


async def _execute(
    settings: Settings,
    argv: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    on_progress: Callable[[dict[str, str]], None] | None,
    cancel: asyncio.Event | None,
    capture: bytearray | None,
    capture_cap: int,
) -> ToolResult:
    if not argv:
        raise MediaError("tool_failed", "empty command")
    tool = Path(argv[0]).name
    if cancel is not None and cancel.is_set():
        raise MediaError("cancelled", f"{tool} cancelled before start")
    started = time.monotonic()
    limits = _limits(settings, timeout_s)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=_child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # own process group: killpg reaches every child
            preexec_fn=lambda: _apply_limits(limits),
        )
    except OSError as exc:
        raise MediaError("tool_failed", f"{tool} could not be started: {exc.strerror}") from exc

    stdout, stderr = proc.stdout, proc.stderr
    assert stdout is not None and stderr is not None
    tail: deque[bytes] = deque()

    async def run() -> int:
        out_reader = (
            _read_capped(stdout, capture, capture_cap)
            if capture is not None
            else _read_progress(stdout, on_progress)
        )
        await asyncio.gather(out_reader, _read_tail(stderr, tail))
        return await proc.wait()

    work = asyncio.ensure_future(run())
    waiters: set[asyncio.Future[Any]] = {work}
    cancel_wait: asyncio.Future[Any] | None = None
    if cancel is not None:
        cancel_wait = asyncio.ensure_future(cancel.wait())
        waiters.add(cancel_wait)
    try:
        done, _ = await asyncio.wait(
            waiters, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
    except BaseException:  # the caller was cancelled: never leave the tool running
        _kill_group(proc)
        work.cancel()
        if cancel_wait is not None:
            cancel_wait.cancel()
        await asyncio.shield(proc.wait())
        raise
    finally:
        if cancel_wait is not None and not cancel_wait.done():
            cancel_wait.cancel()

    if work not in done:
        _kill_group(proc)
        with contextlib.suppress(Exception):
            await work
        await proc.wait()
        if cancel is not None and cancel.is_set():
            raise MediaError("cancelled", f"{tool} cancelled")
        raise MediaError(
            "tool_timeout", f"{tool} timed out after {timeout_s:.0f} s", retryable=True
        )
    try:
        rc = work.result()
    except MediaError:
        _kill_group(proc)
        await proc.wait()
        raise
    stderr_tail = b"".join(tail)[-STDERR_TAIL_BYTES:].decode("utf-8", "replace")
    result = ToolResult(rc, stderr_tail, time.monotonic() - started)
    if rc != 0:
        last = next((ln for ln in reversed(stderr_tail.splitlines()) if ln.strip()), "")
        if rc == -signal.SIGXCPU or rc == -signal.SIGKILL:
            last = last or "resource limit reached"
        raise MediaError("tool_failed", f"{tool} exited with {rc}: {last[:300]}")
    return result


async def run_tool(
    settings: Settings,
    argv: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    on_progress: Callable[[dict[str, str]], None] | None = None,
    cancel: asyncio.Event | None = None,
) -> ToolResult:
    """Run FFmpeg/FFprobe sandboxed. `on_progress` receives each `-progress pipe:1` block.

    Raises MediaError tool_timeout (retryable) / cancelled / tool_failed (non-zero exit)."""
    return await _execute(
        settings,
        argv,
        cwd=cwd,
        timeout_s=timeout_s,
        on_progress=on_progress,
        cancel=cancel,
        capture=None,
        capture_cap=0,
    )


async def _capture(
    settings: Settings, argv: list[str], *, cwd: Path, timeout_s: float, cap: int
) -> bytes:
    out = bytearray()
    await _execute(
        settings,
        argv,
        cwd=cwd,
        timeout_s=timeout_s,
        on_progress=None,
        cancel=None,
        capture=out,
        capture_cap=cap,
    )
    return bytes(out)


async def tool_output(
    settings: Settings, argv: list[str], *, cwd: Path, timeout_s: float, cap: int
) -> bytes:
    """What a sandboxed tool prints, at most `cap` bytes. Raises like `run_tool`."""
    return await _capture(settings, argv, cwd=cwd, timeout_s=timeout_s, cap=cap)


# --- sniffing and probing ----------------------------------------------------------------


def sniff(head: bytes) -> str | None:
    """What the first bytes of a file say it is. None for anything else (SVG, HTML, text...)."""
    if len(head) < 4:
        return None
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:4] == b"RIFF" and len(head) >= 12:
        if head[8:12] == b"WAVE":
            return "wav"
        if head[8:12] == b"WEBP":
            return "webp"
        return None
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B "):
            return "m4a"
        if brand == b"qt  ":
            return "mov"
        return "mp4"
    if head.startswith(b"ID3"):
        return "mp3"
    # MPEG audio frame sync (11 bits); layer bits 00 are AAC ADTS, not MP3.
    if head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] >> 1) & 0x03 != 0:
        return "mp3"
    return None


def _read_head(path: Path, n: int = SNIFF_BYTES) -> bytes:
    with path.open("rb") as f:
        return f.read(n)


def mp4_faststart(path: Path) -> bool:
    """True when the top-level `moov` atom precedes `mdat`. Reads atom headers only."""
    try:
        size_total = path.stat().st_size
        with path.open("rb") as f:
            pos = 0
            for _ in range(_MAX_ATOMS):
                if pos + 8 > size_total:
                    return False
                f.seek(pos)
                header = f.read(8)
                if len(header) < 8:
                    return False
                size = int.from_bytes(header[:4], "big")
                kind = header[4:8]
                if kind == b"moov":
                    return True
                if kind == b"mdat":
                    return False
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        return False
                    size = int.from_bytes(ext, "big")
                elif size == 0:  # runs to end of file
                    return False
                if size < 8:
                    return False
                pos += size
    except OSError:
        return False
    return False


def _fraction(value: Any) -> float | None:
    if not isinstance(value, str) or "/" not in value:
        return _num(value)
    num, _, den = value.partition("/")
    try:
        n, d = float(num), float(den)
    except ValueError:
        return None
    if d == 0 or n <= 0:
        return None
    return round(n / d, 3)


def _num(value: Any) -> float | None:
    if value is None or value == "N/A":
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _int(value: Any) -> int | None:
    f = _num(value)
    return int(f) if f is not None else None


def parse_probe(data: dict[str, Any], size_bytes: int, *, faststart: bool = False) -> MediaProbe:
    fmt = data.get("format") or {}
    streams: list[StreamInfo] = []
    for raw in data.get("streams") or []:
        if not isinstance(raw, dict):
            continue
        disposition = raw.get("disposition") or {}
        kind = str(raw.get("codec_type") or "data")
        fps = _fraction(raw.get("avg_frame_rate")) or _fraction(raw.get("r_frame_rate"))
        streams.append(
            StreamInfo(
                index=int(raw.get("index") or 0),
                codec_type=kind,
                codec_name=str(raw.get("codec_name") or "unknown"),
                profile=raw.get("profile"),
                width=_int(raw.get("width")),
                height=_int(raw.get("height")),
                fps=fps if kind == "video" else None,
                pix_fmt=raw.get("pix_fmt"),
                sample_rate=_int(raw.get("sample_rate")),
                channels=_int(raw.get("channels")),
                bit_rate=_int(raw.get("bit_rate")),
                duration_s=_num(raw.get("duration")),
                attached_pic=bool(disposition.get("attached_pic")),
            )
        )
    duration = _num(fmt.get("duration"))
    if duration is None:
        durations = [s.duration_s for s in streams if s.duration_s]
        duration = max(durations) if durations else 0.0
    return MediaProbe(
        format_name=str(fmt.get("format_name") or ""),
        duration_s=float(duration),
        size_bytes=_int(fmt.get("size")) or size_bytes,
        bit_rate=_int(fmt.get("bit_rate")),
        streams=tuple(streams),
        faststart=faststart,
    )


async def _probe(settings: Settings, path: Path, demuxers: tuple[str, ...] | None) -> MediaProbe:
    try:
        size = (await asyncio.to_thread(path.stat)).st_size
    except OSError as exc:
        raise MediaError("probe_failed", "file not found") from exc
    argv = [
        settings.MUSIC_FFPROBE_PATH,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        *INPUT_GUARD,
    ]
    if demuxers:
        argv += ["-format_whitelist", ",".join(demuxers)]
    argv.append(file_arg(path))
    try:
        raw = await _capture(
            settings, argv, cwd=path.parent, timeout_s=PROBE_TIMEOUT_S, cap=_MAX_JSON_BYTES
        )
        data = json.loads(raw.decode("utf-8", "replace"))
    except MediaError as exc:
        if exc.code == "tool_timeout":
            raise
        raise MediaError("probe_failed", "FFprobe could not read the file") from exc
    except ValueError as exc:
        raise MediaError("probe_failed", "FFprobe returned unreadable output") from exc
    if not isinstance(data, dict):
        raise MediaError("probe_failed", "FFprobe returned unreadable output")
    name = str((data.get("format") or {}).get("format_name") or "")
    faststart = False
    if {"mov", "mp4"} & set(name.split(",")):
        faststart = await asyncio.to_thread(mp4_faststart, path)
    return parse_probe(data, size, faststart=faststart)


async def probe(settings: Settings, path: Path) -> MediaProbe:
    """FFprobe a local media file: no network protocols, only the media demuxers this service
    accepts (MEDIA_DEMUXERS). MediaError("probe_failed")."""
    return await _probe(settings, path, MEDIA_DEMUXERS)


def _agrees(kind: str, probe_result: MediaProbe) -> bool:
    names = set(probe_result.format_name.split(","))
    return bool(names & _PROBE_NAMES.get(kind, frozenset()))


async def _sniff_file(path: Path, code: str) -> str | None:
    try:
        head = await asyncio.to_thread(_read_head, path)
    except OSError as exc:
        raise MediaError(code, "file not readable") from exc
    return sniff(head)


async def _probe_as(
    settings: Settings, path: Path, demuxers: tuple[str, ...], code: str, what: str
) -> MediaProbe:
    try:
        return await _probe(settings, path, demuxers)
    except MediaError as exc:
        if exc.code == "tool_timeout":
            raise
        raise MediaError(code, f"not a readable {what} file") from exc


# --- validation ----------------------------------------------------------------------------


async def validate_audio(settings: Settings, path: Path) -> AudioFileInfo:
    """Accept one audio stream (cover art allowed) in an allowed container, within the track
    length limits, with a sane sample rate and channel count. MediaError("invalid_audio")."""
    kind = await _sniff_file(path, "invalid_audio")
    if kind not in (*AUDIO_FORMATS, "mp4", "mov"):
        raise MediaError("invalid_audio", "not a supported audio file (mp3, wav, flac, ogg, m4a)")
    p = await _probe_as(settings, path, AUDIO_DEMUXERS, "invalid_audio", "audio")
    if not _agrees(kind, p):
        raise MediaError("invalid_audio", "file contents do not match its audio format")
    audio = [s for s in p.streams if s.codec_type == "audio"]
    video = [s for s in p.streams if s.codec_type == "video" and not s.attached_pic]
    if video:
        raise MediaError("invalid_audio", "file contains video; upload audio only")
    if len(audio) != 1:
        raise MediaError("invalid_audio", "file must contain exactly one audio stream")
    a = audio[0]
    fmt = "m4a" if kind in ("mp4", "mov") else kind
    if fmt not in AUDIO_FORMATS:
        raise MediaError("unsupported_format", "audio format not allowed")
    duration = p.duration_s or a.duration_s or 0.0
    if duration < settings.MUSIC_MIN_TRACK_SECONDS:
        raise MediaError(
            "invalid_audio", f"track is shorter than {settings.MUSIC_MIN_TRACK_SECONDS:g} s"
        )
    if duration > settings.MUSIC_MAX_TRACK_SECONDS:
        raise MediaError(
            "invalid_audio", f"track is longer than {settings.MUSIC_MAX_TRACK_SECONDS:g} s"
        )
    if a.sample_rate is None or not MIN_SAMPLE_RATE <= a.sample_rate <= MAX_SAMPLE_RATE:
        raise MediaError("invalid_audio", "unsupported sample rate")
    if a.channels is None or not 1 <= a.channels <= MAX_CHANNELS:
        raise MediaError("invalid_audio", "unsupported channel count")
    bit_rate = a.bit_rate or p.bit_rate
    return AudioFileInfo(
        audio_format=fmt,
        codec=a.codec_name,
        duration_s=round(duration, 3),
        bitrate_kbps=round(bit_rate / 1000) if bit_rate else None,
        sample_rate=a.sample_rate,
        channels=a.channels,
    )


async def validate_image(settings: Settings, path: Path) -> MediaProbe:
    """PNG, JPEG or WebP only (never SVG/HTML), 1..8192 px a side. MediaError("invalid_image")."""
    kind = await _sniff_file(path, "invalid_image")
    if kind not in IMAGE_FORMATS:
        raise MediaError("invalid_image", "not a supported image (png, jpeg, webp)")
    p = await _probe_as(settings, path, IMAGE_DEMUXERS, "invalid_image", "image")
    if not _agrees(kind, p):
        raise MediaError("invalid_image", "file contents do not match its image format")
    v = p.video
    if v is None or len([s for s in p.streams if s.codec_type == "video"]) != 1:
        raise MediaError("invalid_image", "file must contain exactly one image")
    if v.codec_name != _IMAGE_CODECS[kind]:
        raise MediaError("invalid_image", "file contents do not match its image format")
    if not v.width or not v.height or v.width > MAX_IMAGE_PX or v.height > MAX_IMAGE_PX:
        raise MediaError("invalid_image", f"image dimensions must be 1..{MAX_IMAGE_PX} px")
    return p


async def validate_video(settings: Settings, path: Path) -> MediaProbe:
    """MP4, MOV or WebM with a real video stream, <= 4096 px each side, <= 600 s.
    MediaError("invalid_video")."""
    kind = await _sniff_file(path, "invalid_video")
    if kind not in (*VIDEO_FORMATS, "m4a"):
        raise MediaError("invalid_video", "not a supported video (mp4, mov, webm)")
    p = await _probe_as(settings, path, VIDEO_DEMUXERS, "invalid_video", "video")
    if not _agrees(kind, p):
        raise MediaError("invalid_video", "file contents do not match its video format")
    v = p.video
    if v is None:
        raise MediaError("invalid_video", "file has no video stream")
    if not v.width or not v.height or v.width > MAX_VIDEO_PX or v.height > MAX_VIDEO_PX:
        raise MediaError("invalid_video", f"video dimensions must be 1..{MAX_VIDEO_PX} px")
    if p.duration_s <= 0 or p.duration_s > MAX_VIDEO_SECONDS:
        raise MediaError("invalid_video", f"video must be 0..{MAX_VIDEO_SECONDS:g} s long")
    return p


# --- decoding and previews -----------------------------------------------------------------


async def decode_pcm(
    settings: Settings, path: Path, sample_rate: int = 22050, max_seconds: float | None = None
) -> npt.NDArray[np.float32]:
    """Decode the first audio stream to mono float32 in -1..1 at `sample_rate`."""
    if not 1000 <= sample_rate <= MAX_SAMPLE_RATE:
        raise ValueError("bad sample rate")
    seconds = max_seconds if max_seconds is not None else settings.MUSIC_MAX_TRACK_SECONDS + 1
    seconds = max(0.1, seconds)
    argv = [
        settings.MUSIC_FFMPEG_PATH,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        str(settings.MUSIC_RENDER_THREADS),
        "-t",
        f"{seconds:.3f}",
        *safe_input_args(path, AUDIO_DEMUXERS),
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ]
    cap = int(seconds * sample_rate * 4) + 1024 * 1024
    raw = await _capture(
        settings,
        argv,
        cwd=path.parent,
        timeout_s=float(settings.MUSIC_RENDER_TIMEOUT_SECONDS),
        cap=cap,
    )
    usable = len(raw) - len(raw) % 4
    samples = np.frombuffer(raw[:usable], dtype="<f4").astype(np.float32)
    samples = np.nan_to_num(samples, nan=0.0, posinf=1.0, neginf=-1.0)
    return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)


async def make_preview(settings: Settings, src: Path, dest: Path) -> None:
    """MP3 96 kbps, 44.1 kHz stereo, metadata stripped. Written to a temp name, then renamed."""
    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    argv = [
        settings.MUSIC_FFMPEG_PATH,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-threads",
        str(settings.MUSIC_RENDER_THREADS),
        *safe_input_args(src, AUDIO_DEMUXERS),
        "-map",
        "0:a:0",
        "-vn",
        "-map_metadata",
        "-1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "96k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-f",
        "mp3",
        file_arg(tmp),
    ]
    try:
        await run_tool(
            settings,
            argv,
            cwd=dest.parent,
            timeout_s=float(settings.MUSIC_RENDER_TIMEOUT_SECONDS),
        )
        await asyncio.to_thread(os.replace, tmp, dest)
    finally:
        with contextlib.suppress(FileNotFoundError):
            await asyncio.to_thread(tmp.unlink)
