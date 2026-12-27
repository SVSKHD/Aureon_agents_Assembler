"""The editor's Claude package (claude-project.json, version 1) as a Studio project.

Claude can deliver a folder in the format the editor imports by itself. Studio reads the same file
and builds the same project (src/lib/claude/manifest.ts and src/features/claude/importer.ts of the
frontend), so it does not matter on which side a package comes in. Everything in it is data:
source code is kept as a file and never run, and what is missing becomes a warning.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from app.studio.documents import AssetRole, Manifest, ManifestAsset, parse_json
from app.studio.errors import StudioError

NAME = "claude-project.json"
VERSION = 1
MAX_BYTES = 2_000_000
STYLE = {"font": "Geist", "size": 7, "color": "#ffffff", "weight": 700, "align": "center"}
TRACKS = {
    "video": "Video", "image": "Image", "text": "Text", "subtitle": "Subtitles",
    "voiceover": "Voiceover", "music": "Music", "sfx": "Sound FX", "logo": "Logo",
    "overlay": "Overlay", "animation": "Animation",
}  # fmt: skip


def _safe(path: str) -> str:
    if (
        path.startswith("/")
        or "\\" in path
        or any(p in ("", ".", "..") for p in path.split("/"))
        or re.search(r"[\x00-\x1f:]", path)
    ):
        raise ValueError("unsafe path")
    return path


File = Annotated[str, Field(min_length=1, max_length=300), AfterValidator(_safe)]
Seconds = Annotated[float, Field(ge=0, le=3600)]


class _Read(BaseModel):
    """Exact types; fields the format does not have are left out, as the editor does."""

    model_config = ConfigDict(strict=True, extra="ignore")


class Text(_Read):
    text: str = Field(max_length=500)
    x: float = Field(default=50, ge=0, le=100)
    y: float = Field(default=50, ge=0, le=100)
    size: float = Field(default=7, ge=1, le=30)
    color: str = Field(default="#ffffff", pattern=r"^#[0-9a-fA-F]{6}$")


class Claim(_Read):
    claim: str = Field(max_length=500)
    url: str = Field(max_length=1000)


class Unrecreatable(_Read):
    engine: str = Field(max_length=60)
    source: File | None = None


class Scene(_Read):
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,60}$")
    role: Literal[
        "Hook", "Rehook", "Data", "Explanation", "Demonstration", "Comparison", "Payoff", "CTA",
        "Custom",
    ] = "Custom"  # fmt: skip
    title: str = Field(max_length=200)
    durationSec: float = Field(ge=0.2, le=600)
    script: str = Field(default="", max_length=10_000)
    clip: File | None = None
    image: File | None = None
    model: File | None = None
    narration: File | None = None
    text: list[Text] = Field(default=[], max_length=30)
    transition: Literal[
        "cut", "fade", "crossfade", "dissolve", "slide", "push", "wipe", "zoom", "blur", "flash",
        "glitch", "directional", "shape", "brand", "whip", "dirblur", "camera3d", "pushpull",
        "liquid", "particles",
    ] = "cut"  # fmt: skip
    camera: str | None = Field(default=None, max_length=200)
    animation: str | None = Field(default=None, max_length=200)
    sources: list[Claim] = Field(default=[], max_length=50)
    unrecreatable: Unrecreatable | None = None


class Caption(_Read):
    start: Seconds = Field(alias="from")
    to: Seconds
    text: str = Field(max_length=1000)


class Sound(_Read):
    path: File
    atSec: Seconds


class Package(_Read):
    format: Literal["spasta.claude-project"]
    version: Literal[1]
    sample: bool = False
    brandId: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    language: str = Field(default="en", max_length=40)
    fps: int = Field(default=30, ge=1, le=120)
    width: int = Field(default=1080, ge=16, le=8192)
    height: int = Field(default=1920, ge=16, le=8192)
    final: File | None = None
    cover: File | None = None
    caption: str = Field(default="", max_length=10_000)
    hashtags: list[Annotated[str, Field(max_length=100)]] = Field(default=[], max_length=60)
    scenes: list[Scene] = Field(min_length=1, max_length=100)
    captions: list[Caption] = Field(default=[], max_length=2000)
    music: File | None = None
    sfx: list[Sound] = Field(default=[], max_length=200)
    sources: list[File] = Field(default=[], max_length=1000)
    refs: dict[str, Annotated[str, Field(pattern=r"^spasta://[A-Za-z0-9_./-]+$")]] = {}


_SOUND = ("wav", "mp3", "ogg", "m4a", "aac")
# What the package calls a file -> what Studio calls it, and the formats the editor accepts.
ROLES: dict[str, tuple[AssetRole, tuple[str, ...]]] = {
    "final": ("original_video", ("mp4", "webm")),
    "cover": ("cover", ("png", "jpg", "jpeg", "webp")),
    "clip": ("scene", ("mp4", "webm", "mov")),
    "image": ("image", ("png", "jpg", "jpeg", "webp", "gif", "svg")),
    "model": ("model", ("glb", "gltf", "obj")),
    "narration": ("narration", _SOUND),
    "music": ("music", _SOUND),
    "sfx": ("sound_effect", _SOUND),
    "source": (
        "source",
        (
            "py", "ts", "tsx", "js", "jsx", "json", "blend", "md", "txt", "css", "html", "svg",
            "srt", "glsl",
        ),
    ),
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class Checked:
    package: Package
    files: dict[str, tuple[str, str]]  # path -> role, state (present, server, missing, unsupported)
    warnings: list[str]
    manifest: Manifest  # the same folder as Studio's own importer describes it


def _bad(message: str) -> StudioError:
    return StudioError(422, "invalid_manifest", message)


def parse(raw: bytes) -> Package:
    if len(raw) > MAX_BYTES:
        raise StudioError(413, "json_too_large", f"{NAME} is larger than 2 MB.")
    data = parse_json(raw)
    version = data.get("version") if isinstance(data, dict) else None
    if type(version) in (int, float) and version > VERSION:  # type: ignore[operator]
        raise _bad(f"Version {version} of {NAME} is newer than Studio reads ({VERSION}).")
    try:
        package = Package.model_validate(data)
    except ValidationError as exc:
        where = ".".join(str(p) for p in exc.errors()[0]["loc"])[:120]
        raise _bad(f"{NAME} is invalid at '{where}'.") from None
    if len({s.id for s in package.scenes}) != len(package.scenes):
        raise _bad(f"{NAME} uses a scene ID twice.")
    return package


def declared(m: Package) -> dict[str, str]:
    """Path -> role. A file named twice keeps its first role."""
    out: dict[str, str] = {}

    def add(path: str | None, role: str) -> None:
        if path:
            out.setdefault(path, role)

    add(m.final, "final")
    add(m.cover, "cover")
    add(m.music, "music")
    for s in m.scenes:
        add(s.clip, "clip")
        add(s.image, "image")
        add(s.model, "model")
        add(s.narration, "narration")
        add(s.unrecreatable.source if s.unrecreatable else None, "source")
    for x in m.sfx:
        add(x.path, "sfx")
    for path in m.sources:
        add(path, "source")
    return out


def asset_id(path: str) -> str:
    """The same file name always gets the same ID, so a second import is recognised."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", path).strip("-._")[:60] or "file"
    return f"{name}-{hashlib.sha256(path.encode()).hexdigest()[:8]}"


def check(m: Package, project_id: str, exists: Callable[[str], bool]) -> Checked:
    files, warnings = {}, []
    for path, role in declared(m).items():
        extension = path.rpartition(".")[2].lower() if "." in path else ""
        if extension not in ROLES[role][1]:
            state = "unsupported"
            warnings.append(f"{path}: this format is not supported for a {role} file.")
        elif exists(path):
            state = "present"
        elif path in m.refs:
            state = "server"
            warnings.append(f"{path}: only a reference was delivered, not the file.")
        else:
            state = "missing"
            warnings.append(f"{path}: not in the package.")
        files[path] = (role, state)
    if not m.final:
        warnings.append("No finished MP4, so approval will need a render.")
    if (m.width, m.height) != (1080, 1920):
        warnings.append(f"Frame size is {m.width} \u00d7 {m.height}, not 1080 \u00d7 1920.")
    for s in m.scenes:
        if s.unrecreatable:
            warnings.append(
                f"{s.title}: {s.unrecreatable.engine} effects cannot be edited here. The rendered "
                "clip can be replaced; its source is kept."
            )
        if not (s.clip or s.image or s.model or s.text):
            warnings.append(f"{s.title}: no picture declared.")
    present = [
        ManifestAsset(id=asset_id(p), path=p, role=ROLES[role][0])
        for p, (role, state) in files.items()
        if state == "present"
    ]
    if not present:
        raise _bad(f"None of the files that {NAME} names is in the folder.")
    try:
        manifest = Manifest(
            version=1, brand_id=m.brandId, project_id=project_id, title=m.title, assets=present
        )
    except ValidationError:
        raise _bad(f"{NAME} names an unknown brand or too many files.") from None
    return Checked(m, files, warnings, manifest)


def _round(x: float) -> int:
    return math.floor(x + 0.5)  # as JavaScript does


def now_text() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def origin_of(
    kind: str, now: str, sources: list[dict[str, Any]], warnings: list[str], **more: Any
) -> dict[str, Any]:
    """Where a project came from, as the editor notes it."""
    return {
        "kind": kind, "importedAt": now, "sources": sources, "flattened": False,
        "warnings": [w[:500] for w in warnings[:200]],
        # The browser's own hashes. Studio decides by its own (StudioRevision.visual_hash).
        "contentKey": "", "sceneHashes": {}, **more,
    }  # fmt: skip


def build(found: Checked, assets: list[dict[str, Any]]) -> dict[str, Any]:
    """The project the editor's own importer makes. `assets`: rows with sha256, bytes and facts."""
    m, fps = found.package, found.package.fps
    by_id = {a["id"]: a for a in assets}

    def get(path: str | None) -> dict[str, Any] | None:
        return by_id.get(asset_id(path)) if path and found.files[path][0] != "source" else None

    def facts(a: Mapping[str, Any]) -> Mapping[str, Any]:
        out: Mapping[str, Any] = (a.get("meta") or {}).get("media") or {}
        return out

    clips: list[dict[str, Any]] = []

    def clip(
        track: str, ident: str, scene: str | None, name: str, frames: int, **more: Any
    ) -> None:
        clips.append(
            {
                "id": ident, "sceneId": scene, "start": 0, "sourceIn": 0, "sourceFps": 30,
                "extend": "none", "track": track, "trackId": track,
                "transform": {"x": 50, "y": 50, "scale": 1, "rotation": 0, "opacity": 1},
                "volume": 1, "speed": 1, "fadeIn": 0, "fadeOut": 0, "keyframes": [],
                "locked": False, "hidden": False, "name": name, "duration": frames, **more,
            }
        )  # fmt: skip

    def at(x: float, y: float) -> dict[str, float]:
        return {"x": x, "y": y, "scale": 1, "rotation": 0, "opacity": 1}

    scenes: list[dict[str, Any]] = []
    starts: list[int] = []
    total = 0
    for i, x in enumerate(m.scenes):
        sid, length = f"scene_{x.id}", _round(x.durationSec * fps)
        if length < 1:
            raise _bad(f"Scene {x.id} is shorter than one frame.")
        video, image = get(x.clip), get(x.image)
        model, voice = get(x.model), get(x.narration)
        move = 0
        if i and x.transition != "cut":
            move = min(_round(fps / 3), length, scenes[-1]["duration"])
        shown = video or image or model
        meta = {
            "role": x.role, "script": x.script, "sources": [s.model_dump() for s in x.sources],
            "camera": x.camera, "animation": x.animation,
            "narrationAssetId": voice and voice["id"], "visualAssetId": shown and shown["id"],
        }  # fmt: skip
        scenes.append(
            {
                "id": sid, "name": x.title, "duration": length, "background": "#101013",
                "transition": {"type": x.transition if move else "cut", "frames": move},
                "meta": {k: v for k, v in meta.items() if v is not None},
            }
        )  # fmt: skip
        starts.append(total)
        total += length
        if video:
            rate = facts(video).get("fps")
            clip(
                "video", f"{sid}_video", sid, x.title, length, assetId=video["id"],
                sourceFps=_round(float(Fraction(str(rate)))) if rate else fps,
                extend="hold", fit="cover", volume=0,
            )  # fmt: skip
        elif image:
            clip("image", f"{sid}_image", sid, x.title, length, assetId=image["id"], fit="cover")
        elif x.clip or x.image:
            clip("video", f"{sid}_video", sid, f"{x.title} (file missing)"[:200], length)
        for n, t in enumerate(x.text):
            clip(
                "text", f"{sid}_text{n + 1}", sid, t.text[:40], length, text=t.text,
                style={**STYLE, "size": t.size, "color": t.color}, transform=at(t.x, t.y),
            )  # fmt: skip
        if voice:
            heard = math.floor(facts(voice).get("seconds", x.durationSec) * fps + 1e-6)
            clip(
                "voiceover", f"{sid}_voice", sid, f"Narration: {x.title}"[:200],
                max(1, min(length, heard)), assetId=voice["id"], sourceFps=fps, text=x.script,
            )  # fmt: skip
    for n, c in enumerate(m.captions):
        start = _round(c.start * fps)
        if start >= total:
            continue
        i = max(k for k, v in enumerate(starts) if v <= start)
        start -= starts[i]
        length = max(1, min(scenes[i]["duration"] - start, _round((c.to - c.start) * fps)))
        clip(
            "subtitle", f"caption{n + 1}", scenes[i]["id"], c.text[:40], length, start=start,
            text=c.text, style={**STYLE, "size": 4.2}, transform=at(50, 82),
        )  # fmt: skip
    if music := get(m.music):
        length = max(1, min(total, math.floor(facts(music).get("seconds", total / fps) * fps)))
        clip(
            "music", "music", None, "Music", length, assetId=music["id"], sourceFps=fps, volume=0.4
        )
    for n, s in enumerate(m.sfx):
        sound, start = get(s.path), _round(s.atSec * fps)
        if sound and start < total:
            length = max(1, min(total - start, math.floor(facts(sound).get("seconds", 1) * fps)))
            name = s.path.rpartition("/")[2][:200]
            clip(
                "sfx", f"sfx{n + 1}", None, name, length, start=start, assetId=sound["id"],
                sourceFps=fps,
            )  # fmt: skip

    final, cover, warnings = get(m.final), get(m.cover), list(found.warnings)
    seconds = facts(final).get("seconds") if final else None
    if seconds and abs(seconds - total / fps) > 0.2:
        warnings.append(f"The MP4 is {seconds:.1f} s but the scenes add up to {total / fps:.1f} s.")
    sources: list[dict[str, Any]] = []
    for path, (role, state) in found.files.items():
        if role == "source" and state == "present":
            a = by_id[asset_id(path)]
            sources.append({"path": path, "bytes": a["bytes"], "sha256": a["sha256"]})
        elif state != "present" and path in m.refs:
            sources.append({"path": path, "bytes": 0, "ref": m.refs[path]})
    now = now_text()
    shape = m.width / m.height
    origin = origin_of("package", now, sources, warnings, language=m.language, manifestVersion=1)
    out: dict[str, Any] = {
        "schema": 5, "id": found.manifest.project_id, "brandId": m.brandId, "name": m.title,
        "kind": "video", "revision": 1, "fps": fps, "width": m.width, "height": m.height,
        "aspect": "9:16" if shape < 0.7 else "4:5" if shape < 0.9 else "1:1" if shape < 1.2
        else "16:9",
        "brief": "Imported from the sample package" if m.sample else "Imported Claude project",
        "caption": m.caption, "hashtags": " ".join(f"#{h.removeprefix('#')}" for h in m.hashtags),
        "scenes": scenes,
        "tracks": [
            {"id": t, "type": t, "name": name, "locked": False, "hidden": False, "muted": False,
             "solo": False, "volume": 1}
            for t, name in TRACKS.items()
        ],
        "clips": clips, "renderDependencies": ["fonts:Geist"], "licensing": [], "versions": [],
        "rendered": {}, "updatedAt": now, "origin": origin,
    }  # fmt: skip
    if cover:
        out["coverAssetId"] = cover["id"]
    if final:
        origin["originalVideoId"] = final["id"]
    return out
