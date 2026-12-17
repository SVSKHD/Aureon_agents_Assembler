"""FFmpeg render plans for short social videos (Reels/Stories/Shorts) with licensed music.

build_plan() turns a validated RenderIn into an FFmpeg argv list; execute() runs it through
media.run_tool; validate_output() checks the finished MP4 against the request.

Safety rules:
- argv lists only, never a shell string; argv[0] is settings.MUSIC_FFMPEG_PATH.
- Every input is preceded by `-protocol_whitelist file,pipe`, so a crafted file (a playlist,
  a concat list, an HLS manifest) cannot make FFmpeg open network or other protocols.
- Every input and the output must be an absolute path inside the job's work dir or the music
  library; anything else is refused with RenderError("bad_path") before FFmpeg starts.
- No client-supplied text reaches the argv except validated numbers and a colour pattern.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.core.config import Settings
from app.music import storage
from app.music.contracts import MediaError, MediaProbe, RenderError
from app.schemas.music import OutputSpec, RenderIn

_DEFAULT_GUARD: tuple[str, ...] = ("-protocol_whitelist", "file,pipe")
GLOBAL_FLAGS: tuple[str, ...] = (
    "-nostdin",
    "-hide_banner",
    "-nostats",
    "-loglevel",
    "error",
    "-y",
    "-progress",
    "pipe:1",
)
OUTPUT_NAME = "output.mp4"
SAMPLE_RATE = 48000
MAX_AUDIO_KBPS = 128
SLIDE_INPUT_FPS = "1"


@dataclass(slots=True)
class RenderPlan:
    argv: list[str]
    output: Path
    work_dir: Path
    duration_s: float


def input_guard() -> list[str]:
    """media.INPUT_GUARD when media.py provides it (one definition for every FFmpeg call)."""
    try:
        from app.music import media
    except ImportError:  # pragma: no cover - media.py is always present once integrated
        return list(_DEFAULT_GUARD)
    guard = getattr(media, "INPUT_GUARD", _DEFAULT_GUARD)
    if isinstance(guard, str):
        return guard.split()
    return [str(x) for x in guard]


# --- helpers ---------------------------------------------------------------------------------


def _num(x: float) -> str:
    """A compact decimal for argv/filters (never scientific notation)."""
    s = f"{x:.3f}".rstrip("0").rstrip(".")
    return s or "0"


def _checked(settings: Settings, path: Path, work_dir: Path) -> Path:
    if not path.is_absolute():
        raise RenderError("bad_path", "render paths must be absolute")
    resolved = path.resolve()
    roots = (work_dir.resolve(), storage.library_dir(settings).resolve())
    if not any(resolved.is_relative_to(r) for r in roots):
        raise RenderError("bad_path", "render path outside the work dir and the music library")
    return resolved


def _arg(path: Path) -> str:
    """`file:<absolute path>`: never read as an option or another protocol."""
    return f"file:{path}"


def _colour(background: str) -> str:
    return "0x" + background[1:] if background.startswith("#") else background


def _fit(out: OutputSpec) -> str:
    w, h = out.width, out.height
    if out.fit == "cover":
        geo = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    else:
        geo = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={_colour(out.background)}"
        )
    return f"{geo},setsar=1,fps={out.fps},format=yuv420p"


def slide_durations(spec: RenderIn) -> list[float]:
    """Seconds per image: given durations, the rest of the output split evenly among images
    without one. The last image is held to the end when the total falls short."""
    total = spec.output.duration_seconds
    given = [i.duration_seconds for i in spec.images]
    missing = sum(1 for d in given if d is None)
    known = sum(d for d in given if d is not None)
    share = (total - known) / missing if missing else 0.0
    if missing and share <= 0:
        share = total / len(given)
    out = [d if d is not None else share for d in given]
    if sum(out) < total:
        out[-1] += total - sum(out)
    return out


def _music_chain(spec: RenderIn, label: str, dur: float) -> str:
    assert spec.music is not None
    m = spec.music
    parts = ["apad", f"atrim=start=0:end={_num(dur)}", "asetpts=PTS-STARTPTS"]
    parts.append(f"volume={_num(m.volume)}")
    fade_in = min(m.fade_in_seconds, dur)
    fade_out = min(m.fade_out_seconds, dur)
    if fade_in > 0:
        parts.append(f"afade=t=in:st=0:d={_num(fade_in)}")
    if fade_out > 0:
        parts.append(f"afade=t=out:st={_num(max(0.0, dur - fade_out))}:d={_num(fade_out)}")
    parts += [
        f"aresample={SAMPLE_RATE}",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
    ]
    return f"{label}{','.join(parts)}"


# --- plan ------------------------------------------------------------------------------------


def build_plan(
    settings: Settings,
    spec: RenderIn,
    *,
    work_dir: Path,
    inputs: list[Path],
    music: Path | None,
    music_start_s: float,
    music_duration_s: float | None,
    source_has_audio: bool = False,
) -> RenderPlan:
    if not work_dir.is_absolute():
        raise RenderError("bad_path", "work dir must be absolute")
    out = spec.output
    dur = out.duration_seconds
    fps = out.fps
    want = 1 if spec.mode in ("image", "video") else len(spec.images)
    if len(inputs) != want:
        raise RenderError("bad_inputs", f"mode {spec.mode!r} needs {want} input file(s)")
    if (music is None) != (spec.music is None):
        raise RenderError("bad_inputs", "music file and music spec must come together")
    files = [_checked(settings, p, work_dir) for p in inputs]
    music_file = _checked(settings, music, work_dir) if music is not None else None
    output = _checked(settings, work_dir / OUTPUT_NAME, work_dir)
    guard = input_guard()

    threads = str(settings.MUSIC_RENDER_THREADS)
    # Bounded decoder/filter threads: each thread reserves stack address space, and the tool
    # runs under an RLIMIT_AS of MUSIC_FFMPEG_MEMORY_MB (FFmpeg aborts when it is exceeded).
    argv: list[str] = [
        settings.MUSIC_FFMPEG_PATH,
        *GLOBAL_FLAGS,
        "-filter_complex_threads",
        threads,
    ]
    filters: list[str] = []
    fit = _fit(out)

    if spec.mode == "image":
        argv += [*guard, "-threads", "1", "-loop", "1", "-framerate", str(fps), "-t", _num(dur)]
        argv += ["-i", _arg(files[0])]
        filters.append(f"[0:v]{fit}[vout]")
    elif spec.mode == "slideshow":
        durations = slide_durations(spec)
        for f, d in zip(files, durations, strict=True):
            # Stills are read at 1 frame/s and brought to `fps` by the fps filter: all N
            # inputs are open at once, and decoding each at full rate queues enough frames
            # to exceed MUSIC_FFMPEG_MEMORY_MB with 20 phone-size photos.
            argv += [*guard, "-threads", "1", "-loop", "1", "-framerate", SLIDE_INPUT_FPS]
            argv += ["-t", _num(d)]
            argv += ["-i", _arg(f)]
        for i, d in enumerate(durations):
            filters.append(f"[{i}:v]{fit},trim=duration={_num(d)},setpts=PTS-STARTPTS[v{i}]")
        joined = "".join(f"[v{i}]" for i in range(len(files)))
        filters.append(f"{joined}concat=n={len(files)}:v=1:a=0[vout]")
    else:  # video: loop a shorter source, trim a longer one
        argv += [*guard, "-threads", threads, "-stream_loop", "-1", "-t", _num(dur)]
        argv += ["-i", _arg(files[0])]
        filters.append(f"[0:v]{fit}[vout]")

    has_audio = spec.music is not None
    if music_file is not None and spec.music is not None:
        m_idx = len(files)
        remaining = None if music_duration_s is None else music_duration_s - music_start_s
        if spec.music.loop and (remaining is None or remaining < dur):
            argv += [*guard, "-stream_loop", "-1"]
        else:
            argv += [*guard]
        argv += ["-ss", _num(music_start_s), "-i", _arg(music_file)]
        mix = spec.music.mix_with_source and spec.mode == "video" and source_has_audio
        if mix:
            filters.append(_music_chain(spec, f"[{m_idx}:a]", dur) + "[mus]")
            filters.append(
                f"[0:a]apad,atrim=start=0:end={_num(dur)},asetpts=PTS-STARTPTS,"
                f"volume={_num(spec.music.source_volume)},aresample={SAMPLE_RATE},"
                "aformat=sample_fmts=fltp:channel_layouts=stereo[src]"
            )
            filters.append(
                "[src][mus]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                "alimiter=limit=0.95[aout]"
            )
        else:
            filters.append(_music_chain(spec, f"[{m_idx}:a]", dur) + "[aout]")

    argv += ["-filter_complex", ";".join(filters), "-map", "[vout]"]
    if has_audio:
        argv += ["-map", "[aout]"]
    else:
        argv += ["-an"]
    argv += [
        "-c:v",
        "libx264",
        "-preset",
        out.preset,
        "-crf",
        str(out.crf),
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-g",
        str(fps * 2),
    ]
    if has_audio:
        kbps = min(out.audio_bitrate_kbps, MAX_AUDIO_KBPS)
        argv += [
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-b:a",
            f"{kbps}k",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "2",
        ]
    argv += [
        "-t",
        _num(dur),
        "-movflags",
        "+faststart",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-threads",
        threads,
        "-f",
        "mp4",
        _arg(output),
    ]
    return RenderPlan(argv=argv, output=output, work_dir=work_dir.resolve(), duration_s=dur)


# --- validation ------------------------------------------------------------------------------


def validate_output(probe: MediaProbe, spec: RenderIn) -> list[str]:
    """Problems with a finished render ([] = valid)."""
    out = spec.output
    problems: list[str] = []
    if "mp4" not in probe.format_name:
        problems.append(f"container is {probe.format_name}, not mp4")
    if not probe.faststart:
        problems.append("moov atom is not at the start (no fast start)")
    tolerance = max(0.25, 2.0 / out.fps)
    if abs(probe.duration_s - out.duration_seconds) > tolerance:
        problems.append(
            f"duration {probe.duration_s:.2f}s, expected {out.duration_seconds:g}s "
            f"(+/- {tolerance:.2f}s)"
        )
    v = probe.video
    if v is None:
        problems.append("no video stream")
    else:
        if v.codec_name != "h264":
            problems.append(f"video codec {v.codec_name}, expected h264")
        if v.pix_fmt != "yuv420p":
            problems.append(f"pixel format {v.pix_fmt}, expected yuv420p")
        if (v.width, v.height) != (out.width, out.height):
            problems.append(f"size {v.width}x{v.height}, expected {out.width}x{out.height}")
        if v.fps is None or abs(v.fps - out.fps) > 0.5:
            problems.append(f"frame rate {v.fps}, expected {out.fps}")
    a = probe.audio
    want_audio = spec.music is not None
    if want_audio and a is None:
        problems.append("no audio stream")
    elif not want_audio and a is not None:
        problems.append("unexpected audio stream in a silent render")
    elif a is not None:
        if a.codec_name != "aac":
            problems.append(f"audio codec {a.codec_name}, expected aac")
        if (a.profile or "").upper() != "LC":
            problems.append(f"audio profile {a.profile}, expected LC")
        if a.sample_rate != SAMPLE_RATE:
            problems.append(f"sample rate {a.sample_rate}, expected {SAMPLE_RATE}")
        if a.bit_rate is not None and a.bit_rate > 130_000:
            problems.append(f"audio bitrate {a.bit_rate // 1000} kbps > 128 kbps")
    return problems


# --- execution -------------------------------------------------------------------------------


def progress_percent(block: dict[str, str], duration_s: float) -> int | None:
    """Percent done from one `-progress` block (out_time_us; out_time_ms is also µs)."""
    raw = block.get("out_time_us") or block.get("out_time_ms")
    if raw is None or duration_s <= 0:
        return None
    try:
        us = int(raw)
    except ValueError:
        return None
    if us < 0:
        return None
    return max(0, min(99, math.floor(us / 1_000_000 / duration_s * 100)))


async def execute(
    settings: Settings,
    plan: RenderPlan,
    *,
    on_progress: Callable[[int], None],
    cancel: asyncio.Event,
    timeout_s: float | None = None,
) -> None:
    """Run the plan. RenderError("tool_timeout", retryable) / ("cancelled") / ("render_failed")."""
    from app.music import media

    def progress(block: dict[str, str]) -> None:
        pct = progress_percent(block, plan.duration_s)
        if pct is not None:
            on_progress(pct)

    await asyncio.to_thread(plan.work_dir.mkdir, parents=True, exist_ok=True)
    try:
        await media.run_tool(
            settings,
            plan.argv,
            cwd=plan.work_dir,
            timeout_s=float(timeout_s or settings.MUSIC_RENDER_TIMEOUT_SECONDS),
            on_progress=progress,
            cancel=cancel,
        )
    except MediaError as exc:
        code = exc.code if exc.code in ("tool_timeout", "cancelled") else "render_failed"
        raise RenderError(code, exc.message, retryable=exc.retryable) from exc
    if not await asyncio.to_thread(plan.output.is_file):
        raise RenderError("render_failed", "FFmpeg wrote no output")
