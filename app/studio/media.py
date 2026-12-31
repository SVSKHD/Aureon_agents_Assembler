"""FFprobe facts and FFmpeg commands for Studio, run by the sandboxed runner in app/music/media.py.

The commands are plain functions, so what is rendered can be read and tested without FFmpeg.
Every picture piece is encoded with the same settings and without B-frames: pieces can then be
joined by copying, and a piece that did not change is never encoded again.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.music.contracts import MediaError
from app.music.media import (
    INPUT_GUARD,
    MEDIA_DEMUXERS,
    PROBE_TIMEOUT_S,
    file_arg,
    mp4_faststart,
    run_tool,
    tool_output,
)
from app.studio.errors import StudioError
from app.studio.run import Cancelled, RetryLater

PROBED = ("video/", "audio/", "image/")
PROXY_SIDE = 540
MAX_PROBE_BYTES = 4 * 1024 * 1024


def frame_rate(value: Any) -> Fraction | None:
    try:
        f = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    return f if 1 <= f <= 240 else None


def facts(data: dict[str, Any], media_type: str, faststart: bool) -> dict[str, Any]:
    """The part of FFprobe's answer that Studio stores with an asset. ValueError if the file is
    not what its name says."""
    kind = media_type.partition("/")[0]
    streams = [s for s in data.get("streams") or [] if isinstance(s, dict)]
    video = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    out: dict[str, Any] = {"kind": kind}
    seconds = 0.0
    for source in (video if kind == "video" else None, data.get("format"), audio):
        try:
            seconds = float((source or {}).get("duration"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            break
        seconds = 0.0
    if kind in ("video", "image"):
        if video is None or not video.get("width") or not video.get("height"):
            raise ValueError("no picture")
        w, h = int(video["width"]), int(video["height"])
        turn = next(
            (int(d["rotation"]) for d in video.get("side_data_list") or [] if "rotation" in d), 0
        )
        if turn % 180:
            w, h = h, w
        out |= {"width": w, "height": h, "codec": str(video.get("codec_name"))}
    if kind == "video":
        assert video is not None
        fps, base = frame_rate(video.get("avg_frame_rate")), frame_rate(video.get("r_frame_rate"))
        frames = int(video["nb_frames"]) if str(video.get("nb_frames", "")).isdigit() else 0
        if fps is None or seconds <= 0:
            raise ValueError("no frame rate or duration")
        sar = video.get("sample_aspect_ratio")
        out |= {
            "fps": str(fps),
            "frames": frames or None,
            # Only then does frame number n mean the time n / fps.
            "constantRate": bool(frames)
            and fps == base
            and abs(seconds - float(frames / fps)) < max(0.15, 2 / float(fps)),
            "squarePixels": sar in (None, "1:1", "0:1", "N/A"),
            "pixelFormat": video.get("pix_fmt"),
            "colorSpace": video.get("color_space"),
            "colorTransfer": video.get("color_transfer"),
            "faststart": faststart,
        }
    if kind in ("video", "audio"):
        if kind == "audio" and audio is None:
            raise ValueError("no sound")
        out["seconds"] = round(seconds, 3)
        out["audio"] = str(audio.get("codec_name")) if audio else None
        if audio:
            out["sampleRate"] = int(audio.get("sample_rate") or 0) or None
            out["channels"] = int(audio.get("channels") or 0) or None
    return out


class MediaTools:
    """FFmpeg and FFprobe for one job. Tests that are not about FFmpeg replace this."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.threads = settings.MUSIC_RENDER_THREADS

    async def probe(self, path: Path, media_type: str) -> dict[str, Any]:
        """Facts of a video, sound or image file; StudioError when it is not one."""
        # For a name ending in .jpg FFmpeg picks its image2 reader, which is not allowed here: it
        # expands patterns such as %03d in file names. So a JPEG is read as what it has to be.
        reader = ["-f", "jpeg_pipe"] if media_type == "image/jpeg" else []
        argv = [
            self.settings.MUSIC_FFPROBE_PATH, "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", *INPUT_GUARD,
            "-format_whitelist", ",".join(MEDIA_DEMUXERS), *reader, file_arg(path),
        ]  # fmt: skip
        try:
            raw = await tool_output(
                self.settings, argv, cwd=path.parent, timeout_s=PROBE_TIMEOUT_S,
                cap=MAX_PROBE_BYTES,
            )  # fmt: skip
            fast = await asyncio.to_thread(mp4_faststart, path)
            return facts(json.loads(raw), media_type, fast)
        except MediaError as exc:
            if exc.code == "tool_timeout" or "could not be started" in str(exc):
                raise StudioError(503, "media_tools_unavailable", "FFprobe did not run.") from exc
            raise _unreadable(path) from exc
        except (ValueError, TypeError, KeyError):
            raise _unreadable(path) from None

    async def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: float,
        stop: asyncio.Event,
        seconds: float = 0,
        on_part: Callable[[float], None] | None = None,
    ) -> None:
        """Run FFmpeg at the lowest priority. `on_part` gets the finished share, 0..1."""

        def progress(block: dict[str, str]) -> None:
            done = block.get("out_time_us", "")
            if on_part is not None and seconds > 0 and done.isdigit():
                on_part(min(int(done) / 1e6 / seconds, 1.0))

        try:
            await run_tool(
                self.settings,
                ["nice", "-n", "19", self.settings.MUSIC_FFMPEG_PATH, *argv],
                cwd=cwd,
                timeout_s=timeout_s,
                on_progress=progress,
                cancel=stop,
            )
        except MediaError as exc:
            if exc.code == "cancelled":
                raise Cancelled from exc
            if exc.code == "tool_timeout":
                raise RetryLater("render_timeout", "FFmpeg took too long.") from exc
            raise StudioError(422, "render_failed", f"FFmpeg failed: {exc}"[:400]) from exc


def _unreadable(path: Path) -> StudioError:
    return StudioError(422, "unreadable_media", f"{path.name} is not a readable file of its type.")


# --- commands (without the program name) --------------------------------------------------------

_QUIET = ["-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
_PROGRESS = ["-progress", "pipe:1", "-nostats"]


def timescale(fps: Fraction) -> int:
    """Ticks per second in which one frame is a whole number of ticks."""
    ticks = fps.numerator
    while ticks < 10_000:
        ticks *= 2
    return ticks


def _input(path: Path, threads: int, seek: float | None = None) -> list[str]:
    # -threads before -i limits the decoder; after it, only the encoder.
    at = ["-ss", f"{seek:.6f}"] if seek else []
    return ["-threads", str(threads), *at, *INPUT_GUARD, "-i", file_arg(path)]


def _x264(fps: Fraction, threads: int, crf: int, preset: str) -> list[str]:
    return [
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-profile:v", "high",
        "-pix_fmt", "yuv420p", "-bf", "0", "-g", str(max(1, round(2 * fps))),
        "-threads", str(threads), "-r", str(fps), "-fps_mode", "cfr",
        "-video_track_timescale", str(timescale(fps)), "-map_metadata", "-1",
    ]  # fmt: skip


_PICTURE = "scale=trunc((iw+1)/2)*2:trunc((ih+1)/2)*2:flags=lanczos,setsar=1,format=yuv420p"


def picture_args(
    src: Path, out: Path, *, start: int, frames: int, fps: Fraction, threads: int
) -> list[str]:
    """Frames start..start+frames of a constant-rate video, as one joinable piece."""
    # Half a frame early, so rounding can never skip the first wanted frame.
    seek = (start - 0.5) / float(fps) if start else None
    return [
        *_QUIET, *_input(src, threads, seek), "-map", "0:v:0", "-an",
        "-vf", f"setpts=N/({fps})/TB,{_PICTURE}", "-filter_threads", "1",
        "-frames:v", str(frames), *_x264(fps, threads, 18, "fast"), *_PROGRESS,
        "-f", "mp4", file_arg(out),
    ]  # fmt: skip


# An AAC encoder puts 1024 empty samples before the sound. A player skips them because of the
# file's edit list, but exports have none (Meta asks for that): there the muxer would show the
# first frame longer instead, which breaks the constant frame rate. So exports start picture and
# sound packets together (_TOGETHER), and the sound gives up its first 1024 samples (21 ms) to
# stay exactly in step with the picture.
_LEAD = "atrim=start_sample=1024,asetpts=PTS-STARTPTS"
_TOGETHER = ["-bsf:a", "setts=pts=PTS-STARTPTS:dts=DTS-STARTDTS"]


def sound_args(src: Path, out: Path, *, seconds: float, threads: int) -> list[str]:
    """A finished sound mix, made as long as the picture and ready for `join_args` to copy."""
    return [
        *_QUIET, *_input(src, threads), "-map", "0:a:0", "-vn",
        "-af", f"aresample=48000,apad,atrim=duration={seconds:.6f},{_LEAD}", "-ac", "2",
        "-c:a", "aac", "-b:a", "192k", "-map_metadata", "-1", *_PROGRESS,
        "-f", "mp4", file_arg(out),
    ]  # fmt: skip


def cut_sound(segments: Sequence[tuple[int, int]], fps: Fraction) -> str:
    """The filter that cuts the source's sound where the picture is cut."""
    chain, names = [], ""
    for i, (start, end) in enumerate(segments):
        a, b = float(start / fps), float(end / fps)
        chain.append(
            f"[1:a:0]atrim=start={a:.6f}:end={b:.6f},asetpts=PTS-STARTPTS,aresample=48000,"
            f"apad,atrim=duration={b - a:.6f}[a{i}]"
        )
        names += f"[a{i}]"
    return ";".join([*chain, f"{names}concat=n={len(segments)}:v=0:a=1,{_LEAD}[sound]"])


def list_file(pieces: Sequence[Path]) -> str:
    """The joining list of FFmpeg's concat demuxer."""
    quoted = (str(p.absolute()).replace("'", "'\\''") for p in pieces)
    return "".join(f"file '{p}'\n" for p in quoted)


def join_args(
    pieces: Path,
    out: Path,
    *,
    fps: Fraction,
    threads: int,
    sound: Path | None = None,
    cut: str | None = None,
) -> list[str]:
    """Join picture pieces without encoding them again. `sound` is copied, or cut and encoded
    when `cut` is given."""
    args = [*_QUIET, *INPUT_GUARD, "-f", "concat", "-safe", "0", "-i", file_arg(pieces)]
    if sound is not None:
        args += _input(sound, threads)
        if cut:
            args += ["-filter_complex_threads", "1", "-filter_complex", cut]
            args += ["-map", "0:v:0", "-map", "[sound]", "-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        else:
            args += ["-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy"]
        args += _TOGETHER
    else:
        args += ["-map", "0:v:0", "-an"]
    return [
        *args, "-c:v", "copy", "-video_track_timescale", str(timescale(fps)),
        "-map_metadata", "-1", "-movflags", "+faststart",
        # Meta asks for files without edit lists; without B-frames the picture needs none.
        "-use_editlist", "0", *_PROGRESS, "-f", "mp4", file_arg(out),
    ]  # fmt: skip


def measure_args(src: Path, *, sound: bool, threads: int) -> list[str]:
    """Decode the whole file once and write what the filters see to picture.txt and sound.txt in
    the work directory. A damaged frame ends it with an error."""
    chains = [
        "[0:v:0]scale=270:-2,blackdetect=d=0.3:pix_th=0.05,freezedetect=n=0.001:d=3,"
        "metadata=mode=print:file=picture.txt[v]"
    ]
    if sound:
        chains.append(
            "[0:a:0]silencedetect=n=-50dB:d=1.5,ebur128=metadata=1:peak=true,"
            "ametadata=mode=print:file=sound.txt[a]"
        )
    return [
        *_QUIET, "-xerror", *_input(src, threads), "-filter_complex", ";".join(chains),
        "-filter_complex_threads", "1", "-map", "[v]", *(["-map", "[a]"] if sound else []),
        *_PROGRESS, "-f", "null", "-",
    ]  # fmt: skip


def strip_args(
    src: Path, out: Path, *, every: float, tiles: int, columns: int, rows: int, width: int,
    height: int, threads: int,
) -> list[str]:  # fmt: skip
    """Small pictures of the whole video in one JPEG. The last one is repeated where a video ends
    a little early, so no tile is missing."""
    chain = (
        f"fps=1/{every}:start_time=0:round=up,scale={width}:{height}:flags=fast_bilinear,setsar=1,"
        f"tpad=stop_mode=clone:stop={tiles},trim=end_frame={tiles},format=yuvj420p,"
        f"tile={columns}x{rows}"
    )
    return [
        *_QUIET, *_input(src, threads), "-map", "0:v:0", "-an", "-vf", chain,
        "-filter_threads", "1", "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "5",
        "-threads", "1", "-map_metadata", "-1", *_PROGRESS, "-f", "image2", "-update", "1",
        file_arg(out),
    ]  # fmt: skip


def pcm_args(src: Path, out: Path, *, rate: int, seconds: float, threads: int) -> list[str]:
    """The sound as plain 16-bit samples, one channel, silent until it starts."""
    return [
        *_QUIET, *_input(src, threads), "-map", "0:a:0", "-vn", "-t", f"{seconds:.3f}",
        "-af", "aresample=async=1:first_pts=0",
        "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", *_PROGRESS, "-f", "s16le",
        file_arg(out),
    ]  # fmt: skip


# Constant quality of each codec; both look about the same in one row.
QUALITY = {
    "h264": {"high": 17, "standard": 21, "small": 26},
    "hevc": {"high": 20, "standard": 24, "small": 29},
}


def version_args(
    src: Path, out: Path, *, side: int, quality: str, codec: str, fps: Fraction, constant: bool,
    copy_sound: bool, threads: int,
) -> list[str]:  # fmt: skip
    """A finished video in another size, quality or codec. `side`: its shorter side in pixels."""
    crf = str(QUALITY[codec][quality])
    if codec == "hevc":  # hvc1: Apple's players want this name for it
        limits = f"pools={threads}:frame-threads=1:log-level=error"
        video = ["-c:v", "libx265", "-preset", "fast", "-crf", crf, "-x265-params", limits,
                 "-tag:v", "hvc1"]  # fmt: skip
    else:
        video = ["-c:v", "libx264", "-preset", "fast", "-crf", crf, "-profile:v", "high",
                 "-threads", str(threads)]  # fmt: skip
    rate = ["-r", str(fps), "-fps_mode", "cfr", "-video_track_timescale", str(timescale(fps))]
    sound = ["-c:a", "copy"] if copy_sound else ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    scale = f"scale=w='if(gt(iw,ih),-2,{side})':h='if(gt(iw,ih),{side},-2)':flags=lanczos"
    return [
        *_QUIET, *_input(src, threads), "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"{scale},setsar=1,format=yuv420p", "-filter_threads", "1", *video,
        "-g", str(max(1, round(2 * fps))), *(rate if constant else ["-fps_mode", "passthrough"]),
        *sound, "-map_metadata", "-1", "-movflags", "+faststart", *_PROGRESS,
        "-f", "mp4", file_arg(out),
    ]  # fmt: skip


def proxy_args(src: Path, out: Path, *, fps: Fraction, threads: int) -> list[str]:
    """A small copy with the same frame numbers and a key frame every second, for editing."""
    short = f"trunc(min({PROXY_SIDE},{{}})/2)*2"
    scale = (
        f"scale=w='if(gt(iw,ih),-2,{short.format('iw')})':h='if(gt(iw,ih),{short.format('ih')},-2)'"
    )
    return [
        *_QUIET, *_input(src, threads), "-map", "0:v:0", "-map", "0:a:0?",
        # Always the normal range: browsers take full range for it when a file names no primaries.
        "-vf", f"{scale}:out_range=tv,setsar=1,format=yuv420p", "-filter_threads", "1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-bf", "0", "-color_range", "tv",
        "-g", str(max(1, round(fps))), "-threads", str(threads), "-r", str(fps),
        "-fps_mode", "cfr", "-video_track_timescale", str(timescale(fps)),
        "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-map_metadata", "-1",
        "-movflags", "+faststart", *_PROGRESS, "-f", "mp4", file_arg(out),
    ]  # fmt: skip
