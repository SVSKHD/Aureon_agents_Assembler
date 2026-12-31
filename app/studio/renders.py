"""What an export of a revision is made of, and what of it already exists.

- Unchanged picture and sound: the original video is the export. Nothing is rendered.
- A flattened video with frame cuts: its kept frames, in pieces of at most ten seconds on a fixed
  grid of the source. Moving one cut makes only the pieces at that cut again.
- A native timeline: one picture part per scene and one sound part, each with a key over all it
  depends on. A compositor (the ASTRA editor, or a creative job) delivers the parts whose key is
  new; Studio checks, keeps and joins them. Switched on, Studio makes them itself: with the
  editor's own compositor where its engine is installed (engine.py), otherwise those that use only
  what drawable.py lists. A delivered part goes first.
  An unknown dependency always counts as changed, never as unchanged.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioJob, StudioRevision
from app.studio import compose, drawable, engine, jobs, projects
from app.studio.documents import asset_refs, hash_obj
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.media import frame_rate
from app.studio.settings import StudioSettings

CUT_RENDERER = "cut-1"  # change it when the commands in media.py change the result
JOIN_RENDERER = "join-2"
PIECE_SECONDS = 10
MAX_SEGMENTS = 200
MAX_OPEN_RENDERS = 5
AUDIO_TRACKS = frozenset({"voiceover", "music", "sfx"})
SILENT_TRACKS = frozenset(
    {
        "image", "text", "subtitle", "logo", "overlay", "animation", "transition", "shape",
        "adjustment", "mask", "model3d",
    }
)  # fmt: skip
LABELS = frozenset({"name", "locked", "groupId", "soundFrom"})
SOUND_FIELDS = frozenset({"volume", "audioFx", "keepPitch"})
LOOK_FIELDS = frozenset(
    {
        "transform", "style", "effects", "effect", "crop", "mask", "adjust", "blend", "fit", "text",
        "words", "depth", "motionPath", "playback", "parentId",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Part:
    id: str  # "scene:<id>", "sound", or "frames:<start>-<end>"
    kind: str  # picture | sound
    key: str
    frames: int
    scene_id: str | None = None
    start: int = 0  # first source frame of a cut


@dataclass(frozen=True, slots=True)
class Plan:
    mode: str  # original | cut | native
    visual_hash: str
    fps: Fraction
    parts: tuple[Part, ...]
    width: int | None = None
    height: int | None = None
    segments: tuple[tuple[int, int], ...] = ()

    @property
    def frames(self) -> int:
        return sum(p.frames for p in self.parts if p.kind == "picture")


# --- frame cuts ------------------------------------------------------------------------------


def cuttable(source: StudioAsset) -> tuple[Fraction, int]:
    """(fps, frames) of a video whose frames can be addressed by number."""
    m = (source.meta or {}).get("media") or {}
    fps = frame_rate(m.get("fps"))
    if fps is None or not m.get("frames"):
        raise StudioError(
            422, "frames_unknown", "This video's frames could not be counted; use an MP4 or MOV."
        )
    if not m.get("constantRate"):
        raise StudioError(
            422, "variable_frame_rate", "Frames can only be cut in a video of constant frame rate."
        )
    if not m.get("squarePixels", True):
        raise StudioError(422, "non_square_pixels", "The video has non-square pixels.")
    return fps, int(m["frames"])


def frame_edit(
    source: StudioAsset, segments: Sequence[tuple[int, int]], max_seconds: int
) -> dict[str, Any] | None:
    """The frame_edit of a revision: which source frames stay (end-exclusive), in this order.
    None = the whole video, which is the original again."""
    fps, frames = cuttable(source)
    if not 1 <= len(segments) <= MAX_SEGMENTS:
        raise StudioError(422, "invalid_frame_range", f"Give 1 to {MAX_SEGMENTS} frame ranges.")
    merged: list[list[int]] = []
    for start, end in segments:
        if not 0 <= start < end <= frames:
            raise StudioError(
                422, "invalid_frame_range", f"{start}-{end} is not within 0-{frames}."
            )
        if merged and merged[-1][1] == start:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    if sum(b - a for a, b in merged) / fps > max_seconds:
        raise StudioError(422, "render_too_long", f"The limit is {max_seconds} seconds.")
    if merged == [[0, frames]]:
        return None
    return {
        "sourceSha256": source.sha256, "fps": str(fps), "sourceFrames": frames, "segments": merged,
    }  # fmt: skip


def cut_parts(edit: dict[str, Any]) -> tuple[Part, ...]:
    fps = Fraction(edit["fps"])
    grid = max(1, round(fps * PIECE_SECONDS))
    out = []
    for start, end in edit["segments"]:
        at = start
        while at < end:
            to = min(end, (at // grid + 1) * grid)
            key = hash_obj([CUT_RENDERER, edit["sourceSha256"], edit["fps"], at, to])
            out.append(Part(f"frames:{at}-{to}", "picture", key, to - at, start=at))
            at = to
    return tuple(out)


# --- native timelines ------------------------------------------------------------------------


def _without(row: dict[str, Any], *fields: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if not any(k in f for f in fields)}


def _is_cut(scene: dict[str, Any]) -> bool:
    t = scene.get("transition")
    return not t or (isinstance(t, dict) and (t.get("type") == "cut" or t.get("frames") == 0))


def _has_sound(clip: dict[str, Any], media: dict[str, dict[str, Any]]) -> bool:
    if clip["track"] in SILENT_TRACKS:
        return False
    m = media.get(str(clip.get("assetId")))
    return not (m and m.get("kind") in ("video", "image") and not m.get("audio"))


def heard(timeline: dict[str, Any], media: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The clips that make sound, by the editor's rules. `timeline`: compositions expanded."""
    tracks = {t["id"]: t for t in timeline["tracks"]}
    solo = any(t.get("solo") for t in tracks.values())

    def on(c: dict[str, Any]) -> bool:
        t = tracks[c["trackId"]]
        silent = t.get("muted") or c.get("hidden") or (solo and not t.get("solo"))
        # The level without keyframes decides, as in the editor: 0 stays silent.
        return not silent and float(c.get("volume", 1)) * float(t.get("volume", 1)) > 0

    return [
        c for c in timeline["clips"]
        if c.get("assetId") and c.get("extend") != "freeze" and on(c) and _has_sound(c, media)
    ]  # fmt: skip


def _still(clip: dict[str, Any], media: dict[str, dict[str, Any]]) -> bool:
    """True when every frame of a layer is the same picture. Moving such a layer, a logo over the
    whole video for example, draws no scene again."""
    moving = ("keyframes", "fadeIn", "fadeOut", "effects", "words", "motionPath", "particles",
              "scene3d")  # fmt: skip
    ref = clip.get("assetId")
    return not any(clip.get(k) for k in moving) and (
        ref is None or (media.get(ref) or {}).get("kind") == "image"
    )


def native_parts(
    timeline: dict[str, Any], hashes: dict[str, str], media: dict[str, dict[str, Any]]
) -> tuple[Part, ...]:
    """`hashes`: asset id -> sha256. `media`: asset id -> its probed facts."""
    timeline = compose.shown(timeline)
    scenes, clips = timeline["scenes"], timeline["clips"]
    by_id = {c["id"]: c for c in clips}
    # Tracks only decide what is hidden and what lies on top; the order of the rows says both.
    order = {t["id"]: n for n, t in enumerate(timeline["tracks"])}
    hidden = {t["id"] for t in timeline["tracks"] if t.get("hidden")}
    # Not the project's id: a copy of it draws the same pictures. Of the colour tables only those
    # that a layer uses, so that adding one draws nothing again.
    top = {k: v for k, v in timeline.items() if k not in ("id", "scenes", "tracks", "clips")}
    if tables := top.pop("luts", None):
        named = {
            v for c in clips for e in c.get("effects") or []
            for v in (e.get("params") or {}).values() if isinstance(v, str)
        }  # fmt: skip
        if tables := [t for t in tables if t["id"] in named]:
            top["luts"] = tables
    rows = [
        c for c in clips
        if c["track"] not in AUDIO_TRACKS and not c.get("hidden") and c["trackId"] not in hidden
    ]  # fmt: skip
    place = {k: n for n, k in enumerate(drawable.VISUAL)}
    rows.sort(key=lambda c: (place.get(c["track"], 99), order[c["trackId"]]))
    drawn: dict[str | None, list[dict[str, Any]]] = {}
    for c in rows:
        drawn.setdefault(c.get("sceneId"), []).append(c)

    def layers(rows: list[dict[str, Any]], start: int, length: int) -> dict[str, Any]:
        """The clips, every layer they are attached to, wherever that is, and their files."""
        out = {c["id"]: c for c in rows}
        for c in rows:
            up = c.get("parentId")
            while up and up not in out:
                out[up] = by_id[up]
                up = by_id[up].get("parentId")
        refs = sorted({r for c in out.values() for r in asset_refs(c)})
        shown = []
        for c in out.values():
            c = _without(c, LABELS, SOUND_FIELDS)
            moves = [k for k in c.pop("keyframes", None) or [] if k["prop"] != "volume"]
            if moves:
                c["keyframes"] = moves
            if c.get("sceneId") is None:  # over several scenes: only its place in this one counts
                c["start"] -= start
                if _still(c, media):  # and of a layer that never changes, only where it is seen
                    until = min(length, c["start"] + c["duration"])
                    c["start"] = max(0, c["start"])
                    c["duration"] = max(0, until - c["start"])
            shown.append(c)
        return {"clips": shown, "assets": {r: hashes.get(r) for r in refs}}

    parts, start, before = [], 0, None
    starts: dict[str | None, int] = {None: 0}
    for s in scenes:
        starts[s["id"]] = start
        end = start + s["duration"]
        over = [
            c
            for c in drawn.get(None, [])
            if c["start"] < end and c["start"] + c["duration"] > start
        ]
        plain = _without(s, LABELS, frozenset({"transition"}))
        own = [plain, layers(drawn.get(s["id"], []), start, s["duration"])]
        # The later scene draws a transition, over the last picture of the one before it.
        move = None if _is_cut(s) else [s["transition"], before]
        key = hash_obj(
            [JOIN_RENDERER, "picture", top, own, layers(over, start, s["duration"]), move]
        )
        parts.append(Part(f"scene:{s['id']}", "picture", key, s["duration"], scene_id=s["id"]))
        start, before = end, own
    if audible := heard(timeline, media):
        volume = {t["id"]: t.get("volume", 1) for t in timeline["tracks"]}
        pan = {t["id"]: t.get("pan") or 0 for t in timeline["tracks"]}
        rows = []
        for c in audible:
            keys = [k for k in c.get("keyframes") or [] if k["prop"] in ("volume", "speed")]
            at = starts[c.get("sceneId")] + c["start"]
            rows.append(
                _without(c, LABELS, LOOK_FIELDS, frozenset({"sceneId", "trackId"}))
                | {"start": at, "keyframes": keys, "level": volume[c["trackId"]]}
                | ({"pan": pan[c["trackId"]]} if pan[c["trackId"]] else {})
            )
        refs = sorted({c["assetId"] for c in rows})
        files = {r: hashes.get(r) for r in refs}
        key = hash_obj([JOIN_RENDERER, "sound", timeline["fps"], start, rows, files])
        parts.append(Part("sound", "sound", key, start))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class Maker:
    """What makes native parts here: nothing, the editor's engine, or the simple compositor."""

    on: bool = False
    engine: engine.Engine | None = None

    @property
    def version(self) -> str:
        return self.engine.version if self.engine else drawable.VERSION

    @property
    def editor(self) -> str | None:
        """The version of the editor's code that draws here, as far as it is known."""
        return self.engine.editor if self.engine else None

    def key(self, key: str) -> str:
        """Where a part made here is kept: apart from delivered ones, and made again when what
        draws it changes."""
        return hash_obj([self.version, key])


def maker(files: StudioFiles, studio: StudioSettings) -> Maker:
    """Reads files: call it in a thread."""
    if not studio.STUDIO_COMPOSITOR_ENABLED:
        return Maker()
    if not studio.STUDIO_ENGINE_DIR:
        return Maker(True)
    found = engine.find(
        files.root, studio.STUDIO_ENGINE_DIR, studio.STUDIO_ENGINE_BROWSER,
        sandbox=studio.STUDIO_ENGINE_SANDBOX,
    )  # fmt: skip
    # Until the worker with the engine has started once nothing is promised, and the simple
    # compositor does not step in: one export must not mix the two.
    return Maker(found is not None, found)


def drawing(
    rev: StudioRevision, assets: dict[str, StudioAsset], part: Part, by: Maker
) -> tuple[str, ...]:
    """What stands in the way of making this part here. Empty = nothing."""
    assert rev.timeline is not None  # only native plans have such parts
    t = compose.expand(rev.timeline)
    media = {k: (a.meta or {}).get("media") or {} for k, a in assets.items()}
    no: list[str] = []
    if part.kind == "sound":
        used = heard(t, media)
        if by.engine is None:
            no += drawable.sound(used, t["tracks"])
        elif sum(media[i].get("seconds") or 0 for i in {c["assetId"] for c in used}) > (
            engine.MAX_SOUND_S
        ):
            no.append("sound_too_long")
    else:
        assert part.scene_id is not None
        used = drawable.shown(t, part.scene_id)
        no += engine.words(by.engine, used) if by.engine else drawable.picture(t, part.scene_id)
        if t["width"] % 2 or t["height"] % 2 or max(t["width"], t["height"]) > 3840:
            no.append("size")
    for c in used:
        for ref in asset_refs(c):
            a, m = assets.get(ref), media.get(ref) or {}
            if a is None or not a.available:
                no.append("missing_media")
            elif part.kind == "sound":
                no += [] if m.get("audio") else ["unreadable_media"]
            elif ref != c.get("assetId") or c.get("scene3d"):
                continue  # models and textures: only the engine draws them, and it reads them
            elif m.get("kind") not in ("video", "image"):
                no.append("unreadable_media")
            elif m["kind"] == "video" and not (m.get("constantRate") and m.get("squarePixels")):
                no.append("variable_frame_rate")
            elif str(m.get("colorTransfer")) in ("smpte2084", "arib-std-b67"):
                no.append("hdr")
    return tuple(sorted(set(no)))


def ready(files: StudioFiles, brand: str, key: str, by: Maker) -> Path | None:
    """The finished file of a part: delivered, or made by Studio itself."""
    return files.cached(brand, key) or (files.cached(brand, by.key(key)) if by.on else None)


# --- the plan of a revision ------------------------------------------------------------------


def plan(rev: StudioRevision, assets: dict[str, StudioAsset]) -> Plan:
    if not rev.render_required:
        return Plan("original", rev.visual_hash, Fraction(1), ())
    if rev.timeline is not None:
        t = rev.timeline
        fps = frame_rate(t["fps"])
        assert fps is not None  # validated with the timeline
        media = {k: (a.meta or {}).get("media") or {} for k, a in assets.items()}
        parts = native_parts(t, rev.asset_hashes, media)
        return Plan("native", rev.visual_hash, fps, parts, t["width"], t["height"])
    if rev.frame_edit is None:
        raise StudioError(409, "nothing_to_render", "This revision has no video to render.")
    segments = tuple((a, b) for a, b in rev.frame_edit["segments"])
    return Plan(
        "cut", rev.visual_hash, Fraction(rev.frame_edit["fps"]), cut_parts(rev.frame_edit),
        segments=segments,
    )  # fmt: skip


def parts_of(
    rev: StudioRevision, assets: Mapping[str, StudioAsset], timeline: dict[str, Any] | None = None
) -> tuple[Part, ...]:
    """The parts of a revision, or of another timeline in its place, to compare two versions. An
    imported native project has parts too, although its delivered video needs no rendering."""
    t = timeline or rev.timeline
    if t is None:
        return plan(rev, dict(assets)).parts
    hashes = {k: a.sha256 for k, a in assets.items()} | rev.asset_hashes
    media = {k: (a.meta or {}).get("media") or {} for k, a in assets.items()}
    return native_parts(t, hashes, media)


def undrawn(
    files: StudioFiles, brand: str, rev: StudioRevision, assets: dict[str, StudioAsset], p: Plan,
    by: Maker,
) -> dict[str, str]:  # fmt: skip
    """{part id: key} of the parts that somebody else has to deliver."""
    return {
        x.id: x.key
        for x in p.parts
        if ready(files, brand, x.key, by) is None
        and not (by.on and not drawing(rev, assets, x, by))
    }


async def export_of(
    db: AsyncSession, files: StudioFiles, brand: str, project_id: str, visual_hash: str
) -> StudioAsset | None:
    """A finished export of this picture and sound whose file is really there."""
    rows = await db.scalars(
        select(StudioAsset)
        .where(
            StudioAsset.brand_id == brand,
            StudioAsset.project_id == project_id,
            StudioAsset.role == "export",
            StudioAsset.visual_hash == visual_hash,
            StudioAsset.purged_at.is_(None),
        )
        .order_by(StudioAsset.created_at.desc())
    )
    return next((a for a in rows if files.present(a)), None)


async def submit(
    db: AsyncSession,
    files: StudioFiles,
    *,
    brand: str,
    project_id: str,
    revision: int,
    idempotency_key: str,
    actor: uuid.UUID,
    max_seconds: int,
    by: Maker | None = None,
) -> tuple[StudioAsset | None, StudioJob | None, bool]:
    """(finished video, job, job is new). A finished video means that nothing has to be made."""
    await projects.get_project(db, brand, project_id, lock=True, active=True)
    rev = await projects.get_revision(db, brand, project_id, revision)
    assets = await projects.get_assets(db, brand, project_id)
    p = plan(rev, assets)
    if p.mode == "original":
        assert rev.video_asset_id is not None
        return assets[rev.video_asset_id], None, False
    done = await export_of(db, files, brand, project_id, p.visual_hash)
    if done is not None:
        return done, None, False
    if p.frames / p.fps > max_seconds:
        raise StudioError(422, "render_too_long", f"The limit is {max_seconds} seconds.")
    if p.mode == "native":
        missing = await asyncio.to_thread(undrawn, files, brand, rev, assets, p, by or Maker())
        if missing:
            names = ", ".join(sorted(missing)[:10]) + (", ..." if len(missing) > 10 else "")
            raise StudioError(
                409, "parts_missing", f"{len(missing)} parts must be delivered first: {names}."
            )
    job, created = await jobs.submit(
        db,
        brand=brand,
        project_id=project_id,
        kind="render",
        payload={"revision": revision},
        idempotency_key=idempotency_key,
        created_by=actor,
        max_open=MAX_OPEN_RENDERS,
    )
    return None, job, created
