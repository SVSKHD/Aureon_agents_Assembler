"""What an export of a revision is made of, and what of it already exists.

- Unchanged picture and sound: the original video is the export. Nothing is rendered.
- A flattened video with frame cuts: its kept frames, in pieces of at most ten seconds on a fixed
  grid of the source. Moving one cut makes only the pieces at that cut again.
- A native timeline: one picture part per scene and one sound part, each with a key over all it
  depends on. A compositor (the ASTRA editor, or a creative job) delivers the parts whose key is
  new; Studio checks, keeps and joins them. Parts that use only what app/studio/drawable.py lists
  can be made by Studio's own compositor when it is switched on; a delivered part goes first.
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
from app.studio import drawable, jobs, projects
from app.studio.compositor import text_problem
from app.studio.documents import asset_refs, hash_obj
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.media import frame_rate

CUT_RENDERER = "cut-1"  # change it when the commands in media.py change the result
JOIN_RENDERER = "join-1"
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
LABELS = frozenset({"name", "locked", "groupId"})
SOUND_FIELDS = frozenset({"volume", "audioFx"})
LOOK_FIELDS = frozenset(
    {"transform", "style", "effects", "crop", "mask", "adjust", "blend", "fit", "text", "words"}
)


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
    """The clips that make sound."""
    return [c for c in timeline["clips"] if _has_sound(c, media)]


def native_parts(
    timeline: dict[str, Any], hashes: dict[str, str], media: dict[str, dict[str, Any]]
) -> tuple[Part, ...]:
    """`hashes`: asset id -> sha256. `media`: asset id -> its probed facts."""
    scenes, clips = timeline["scenes"], timeline["clips"]
    by_id = {c["id"]: c for c in clips}
    tracks = timeline["tracks"]
    solo = sorted(t["id"] for t in tracks if t.get("solo"))
    top = {
        k: v
        for k, v in timeline.items()
        if k not in projects.NOT_VISUAL and k not in ("scenes", "tracks", "clips")
    }
    looks = {
        "top": top,
        "solo": solo,
        "tracks": [
            _without(t, LABELS, frozenset({"volume", "muted", "solo"}))
            for t in tracks
            if t["type"] not in AUDIO_TRACKS
        ],
    }

    def with_assets(rows: list[dict[str, Any]]) -> dict[str, Any]:
        refs = sorted({r for c in rows for r in asset_refs(c)})
        return {"clips": rows, "assets": {r: hashes.get(r) for r in refs}}

    drawn: dict[str | None, list[dict[str, Any]]] = {}
    for c in clips:
        if c["track"] not in AUDIO_TRACKS:
            drawn.setdefault(c.get("sceneId"), []).append(c)

    def family(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The clips and every layer they are attached to, wherever that is."""
        out = {c["id"]: c for c in rows}
        for c in rows:
            up = c.get("parentId")
            while up and up not in out:
                out[up] = by_id[up]
                up = by_id[up].get("parentId")
        return [_without(c, LABELS, SOUND_FIELDS) for c in out.values()]

    everywhere = drawn.get(None, [])
    own, offset = [], 0
    for s in scenes:
        data: dict[str, Any] = {
            "scene": _without(s, LABELS),
            **with_assets(family([*drawn.get(s["id"], []), *everywhere])),
        }
        if everywhere:  # clips over several scenes: the scene's place in the video matters
            data["offset"] = offset
        own.append(hash_obj(data))
        offset += s["duration"]
    parts = []
    for i, s in enumerate(scenes):
        # A transition shows two scenes. Which side draws it is the compositor's business.
        near: dict[str, str] = {}
        if i > 0 and not (_is_cut(s) and _is_cut(scenes[i - 1])):
            near["before"] = own[i - 1]
        if i + 1 < len(scenes) and not (_is_cut(s) and _is_cut(scenes[i + 1])):
            near["after"] = own[i + 1]
        key = hash_obj([JOIN_RENDERER, "picture", looks, own[i], near])
        parts.append(Part(f"scene:{s['id']}", "picture", key, s["duration"], scene_id=s["id"]))
    audible = heard(timeline, media)
    if audible:
        used = {c["trackId"] for c in audible}
        key = hash_obj(
            [
                JOIN_RENDERER,
                "sound",
                timeline["fps"],
                [[s["id"], s["duration"], s.get("transition")] for s in scenes],
                [_without(t, LABELS) for t in tracks if t["id"] in used],
                solo,
                with_assets([_without(c, LABELS, LOOK_FIELDS) for c in audible]),
            ]
        )
        parts.append(Part("sound", "sound", key, offset))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class Drawing:
    """Can Studio make this part itself?"""

    problems: tuple[str, ...]  # empty = yes
    assumed: tuple[str, ...]


def own_key(key: str) -> str:
    """Where a part made by Studio's compositor is kept: apart from delivered ones, and made
    again when the compositor changes."""
    return hash_obj([drawable.VERSION, key])


def drawing(
    files: StudioFiles, rev: StudioRevision, assets: dict[str, StudioAsset], part: Part
) -> Drawing:
    t = rev.timeline
    assert t is not None  # only native plans have such parts
    media = {k: (a.meta or {}).get("media") or {} for k, a in assets.items()}
    if part.kind == "sound":
        used = heard(t, media)
        no, yes = drawable.sound(t, used)
    else:
        assert part.scene_id is not None
        no, yes = drawable.picture(t, part.scene_id)
        i = next(n for n, s in enumerate(t["scenes"]) if s["id"] == part.scene_id)
        near = {None, part.scene_id} | ({t["scenes"][i - 1]["id"]} if i else set())
        used = [c for c in t["clips"] if c.get("sceneId") in near and not c.get("hidden")]
        used = [c for c in used if c["track"] in drawable.DRAWN]
        for c in used:
            if c["track"] in drawable.WORDS and (c.get("text") or "").strip():
                no += [x for x in (text_problem(files.root / "fonts", c),) if x]
        if t["width"] % 2 or t["height"] % 2 or max(t["width"], t["height"]) > 3840:
            no.append("size")
    for c in used:
        m, a = media.get(str(c.get("assetId"))), assets.get(str(c.get("assetId")))
        if not c.get("assetId"):
            continue
        if a is None or not a.available:
            no.append("missing_media")
        elif part.kind == "sound":
            no += [] if (m or {}).get("audio") else ["unreadable_media"]
        elif (m or {}).get("kind") not in ("video", "image"):
            no.append("unreadable_media")
        elif (
            m and m["kind"] == "video" and (not m.get("constantRate") or not m.get("squarePixels"))
        ):
            no.append("variable_frame_rate")
        elif str((m or {}).get("colorTransfer")) in ("smpte2084", "arib-std-b67"):
            no.append("hdr")
    return Drawing(tuple(sorted(set(no))), tuple(yes))


def ready(files: StudioFiles, brand: str, key: str, own: bool) -> Path | None:
    """The finished file of a part: delivered, or made by Studio itself."""
    return files.cached(brand, key) or (files.cached(brand, own_key(key)) if own else None)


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
    compositor: bool,
) -> dict[str, str]:  # fmt: skip
    """{part id: key} of the parts that somebody else has to deliver."""
    return {
        x.id: x.key
        for x in p.parts
        if ready(files, brand, x.key, compositor) is None
        and not (compositor and not drawing(files, rev, assets, x).problems)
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
    compositor: bool = False,
) -> tuple[StudioAsset | None, StudioJob | None, bool]:
    """(finished video, job, job is new). A finished video means that nothing has to be made."""
    await projects.get_project(db, brand, project_id, active=True)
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
        missing = await asyncio.to_thread(undrawn, files, brand, rev, assets, p, compositor)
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
