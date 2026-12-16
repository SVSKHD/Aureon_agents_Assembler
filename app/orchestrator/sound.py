"""Sound Studio gateway (Phase 6, docs/44): licences, Reel recipes and an FFmpeg plan. No audio is
processed here.

The rule the brief sets: third-party audio is not assumed to be licensed for commercial use.
So an asset is usable in a commercial Reel only if its record says so, explicitly and with
evidence, and the record has not expired. Anything unknown is refused.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Literal

Source = Literal["licensed_library", "user_upload", "generated_tts"]
Commercial = Literal["allowed", "prohibited", "unknown"]
Track = Literal["music", "narration"]


class ReelKind(StrEnum):
    IMAGE_WITH_MUSIC = "image_with_music"
    IMAGE_WITH_NARRATION = "image_with_narration"
    IMAGE_WITH_MUSIC_AND_NARRATION = "image_with_music_and_narration"
    SILENT = "silent_reel"


REEL_TRACKS: Mapping[ReelKind, frozenset[Track]] = {
    ReelKind.IMAGE_WITH_MUSIC: frozenset({"music"}),
    ReelKind.IMAGE_WITH_NARRATION: frozenset({"narration"}),
    ReelKind.IMAGE_WITH_MUSIC_AND_NARRATION: frozenset({"music", "narration"}),
    ReelKind.SILENT: frozenset(),
}


class SoundError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class License:
    """What the record says about commercial use. `evidence` points at the licence document."""

    commercial_use: Commercial
    spdx: str | None = None
    evidence: str | None = None
    expires_at: datetime | None = None
    attribution_required: bool = False


@dataclass(frozen=True, slots=True)
class AudioAsset:
    id: str
    kind: Literal["music", "sfx", "narration"]
    source: Source
    duration_seconds: float
    license: License
    uploader_confirmed_rights: bool = False  # for user uploads only

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.id):
            raise SoundError("asset id must be 1-64 letters, digits, _ or -")
        if not 0 < self.duration_seconds <= 3600:
            raise SoundError("duration must be between 0 and 3600 seconds")


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    reason: str


def commercial_use(asset: AudioAsset, *, now: datetime | None = None) -> Decision:
    """Whether this asset may appear in a commercial Reel. Default: refused."""
    now = now or datetime.now(UTC)
    lic = asset.license
    if lic.commercial_use == "prohibited":
        return Decision(False, "licence prohibits commercial use")
    if lic.commercial_use != "allowed":
        return Decision(False, "commercial use is not established by the licence record")
    if lic.expires_at is not None and lic.expires_at <= now:
        return Decision(False, "licence has expired")
    if not lic.evidence:
        return Decision(False, "no licence evidence is recorded")
    if asset.source == "user_upload" and not asset.uploader_confirmed_rights:
        return Decision(False, "uploader has not confirmed they hold the rights")
    if asset.source == "generated_tts" and not lic.spdx:
        return Decision(False, "generated narration needs the voice licence recorded")
    return Decision(True, "licensed for commercial use")


def validate_reel(
    kind: ReelKind,
    tracks: Mapping[Track, AudioAsset],
    *,
    now: datetime | None = None,
) -> list[str]:
    """Problems with a Reel plan. An empty list means the plan may be produced."""
    problems: list[str] = []
    needed = REEL_TRACKS[kind]
    for track in sorted(needed):
        if track not in tracks:
            problems.append(f"{kind.value} needs a {track} track")
    for track in sorted(set(tracks) - needed):
        problems.append(f"{kind.value} does not use a {track} track")
    for track, asset in tracks.items():
        if track not in needed:
            continue
        if asset.kind != track:
            problems.append(f"asset {asset.id} is {asset.kind}, not {track}")
        decision = commercial_use(asset, now=now)
        if not decision.allowed:
            problems.append(f"{track} asset {asset.id}: {decision.reason}")
    return problems


_SAFE_ROOT = PurePosixPath("/data/reels")


def ffmpeg_plan(
    kind: ReelKind,
    *,
    image: str,
    output: str,
    music: str | None = None,
    narration: str | None = None,
    duration_seconds: float,
) -> list[str]:
    """An FFmpeg argument list (never a shell string) for one Reel. Paths must sit under the
    reels storage root; anything else, or any `..`, is refused before FFmpeg would see it."""
    if not 1 <= duration_seconds <= 180:
        raise SoundError("a Reel is 1-180 seconds")
    paths = {"image": image, "output": output}
    if music is not None:
        paths["music"] = music
    if narration is not None:
        paths["narration"] = narration
    for name, raw in paths.items():
        p = PurePosixPath(raw)
        if not p.is_absolute() or ".." in p.parts or _SAFE_ROOT not in (p, *p.parents):
            raise SoundError(f"{name} path must sit under {_SAFE_ROOT}")
    needed = REEL_TRACKS[kind]
    if ("music" in needed) != (music is not None) or ("narration" in needed) != (
        narration is not None
    ):
        raise SoundError(f"{kind.value} audio inputs do not match the recipe")

    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", image]
    if music is not None:
        argv += ["-i", music]
    if narration is not None:
        argv += ["-i", narration]
    argv += ["-t", f"{duration_seconds:.2f}", "-r", "30", "-pix_fmt", "yuv420p"]
    if kind is ReelKind.SILENT:
        argv += ["-an"]
    elif kind is ReelKind.IMAGE_WITH_MUSIC:
        argv += ["-map", "0:v", "-map", "1:a", "-shortest", "-c:a", "aac"]
    elif kind is ReelKind.IMAGE_WITH_NARRATION:
        argv += ["-map", "0:v", "-map", "1:a", "-shortest", "-c:a", "aac"]
    else:
        argv += [
            "-filter_complex",
            "[1:a]volume=0.25[m];[2:a][m]amix=inputs=2:duration=shortest[a]",
            "-map",
            "0:v",
            "-map",
            "[a]",
            "-c:a",
            "aac",
        ]
    argv += ["-c:v", "libx264", output]
    return argv
