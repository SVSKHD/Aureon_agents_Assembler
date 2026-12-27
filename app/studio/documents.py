"""Studio documents: strict JSON, the folder manifest, timeline checks and content hashes.

Ported from the B8 reference (app/studio/b8/studio_backend/core.py), with two corrections:
deeply nested input is refused instead of exhausting the stack, and the parent-layer check is
linear (a chain is walked once), so 10,000 clips validate in well under a second.
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field

from app.studio.errors import StudioError

IDENT = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$"
FOLDER = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"
SHA256 = r"^[0-9a-f]{64}$"
MAX_JSON = 12 * 1024 * 1024
MAX_DEPTH = 64
MAX_CAPTION = 10_000
_SCHEMA_FILE = Path(__file__).parent / "b8" / "contracts" / "project.schema.json"
_IDENT_RE = re.compile(IDENT)

AssetRole = Literal[
    "original_video", "cover", "caption", "scene", "image", "narration", "music",
    "sound_effect", "model", "source", "other",
]  # fmt: skip


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ManifestAsset(Strict):
    id: str = Field(pattern=IDENT)
    path: str = Field(min_length=1, max_length=500)
    role: AssetRole
    sha256: str | None = Field(default=None, pattern=SHA256)
    license: str = Field(default="", max_length=500)
    attribution: str = Field(default="", max_length=500)


class Manifest(Strict):
    version: Literal[1]
    brand_id: str = Field(pattern=FOLDER)
    project_id: str = Field(pattern=IDENT)
    title: str = Field(min_length=1, max_length=200)
    assets: list[ManifestAsset] = Field(min_length=1, max_length=1000)
    native_project: str | None = Field(default=None, max_length=500)
    caption: str = Field(default="", max_length=MAX_CAPTION)


def stable(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def hash_obj(obj: Any) -> str:
    return hashlib.sha256(stable(obj).encode()).hexdigest()


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_json(raw: bytes) -> Any:
    """Finite, bounded JSON that PostgreSQL's jsonb accepts, or StudioError."""
    if len(raw) > MAX_JSON:
        raise StudioError(413, "json_too_large", "The JSON file exceeds the size limit.")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise StudioError(422, "invalid_json", "The file must contain valid finite JSON.") from None
    check_shape(data)
    return data


def check_shape(data: Any) -> None:
    """Bounded nesting, finite numbers and no NUL characters, without recursion."""
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise StudioError(422, "json_too_deep", "The document is nested too deeply.")
        if isinstance(node, dict):
            for k, v in node.items():
                if "\x00" in k:
                    raise StudioError(422, "invalid_text", "Text must not contain NUL characters.")
                stack.append((v, depth + 1))
        elif isinstance(node, list):
            stack.extend((v, depth + 1) for v in node)
        elif isinstance(node, str) and "\x00" in node:
            raise StudioError(422, "invalid_text", "Text must not contain NUL characters.")
        elif isinstance(node, float) and (node != node or node in (float("inf"), float("-inf"))):
            raise StudioError(422, "invalid_json", "Numbers must be finite.")


@lru_cache
def _v3() -> Draft202012Validator:
    return Draft202012Validator(json.loads(_SCHEMA_FILE.read_text()))


REQUIRED = frozenset(
    "schema id brandId name kind revision fps width height aspect brief caption scenes tracks "
    "clips renderDependencies licensing versions rendered updatedAt".split()
)


def _bad(message: str, code: str = "invalid_timeline") -> StudioError:
    return StudioError(422, code, message)


def _rows(data: dict[str, Any], field: str, lo: int, hi: int) -> dict[str, dict[str, Any]]:
    rows = data[field]
    if not isinstance(rows, list) or not lo <= len(rows) <= hi:
        raise _bad(f"Invalid {field} list.")
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        rid = row.get("id") if isinstance(row, dict) else None
        if not isinstance(rid, str) or not _IDENT_RE.fullmatch(rid) or rid in out:
            raise _bad(f"Invalid or duplicate {field} ID.")
        out[rid] = row
    return out


def _int(value: Any, lo: int, hi: int) -> bool:
    return type(value) is int and lo <= value <= hi


def _asset_refs(clip: dict[str, Any]) -> list[Any]:
    refs = [clip.get("assetId")]
    scene3d = clip.get("scene3d")
    if isinstance(scene3d, dict):
        objects = scene3d.get("objects") or []
        if not isinstance(objects, list):
            raise _bad("Invalid 3D objects.")
        for ob in objects:
            if not isinstance(ob, dict):
                raise _bad("Invalid 3D object.")
            material = ob.get("material") or {}
            if not isinstance(material, dict):
                raise _bad("Invalid 3D material.")
            refs += [ob.get("assetId"), material.get("mapAssetId"), material.get("normalAssetId")]
        environment = scene3d.get("environment") or {}
        if not isinstance(environment, dict):
            raise _bad("Invalid 3D environment.")
        refs.append(environment.get("assetId"))
    return [r for r in refs if r]


def _check_parents(clips: dict[str, dict[str, Any]]) -> None:
    done: set[str] = set()  # clips whose whole chain is known to end
    for start in clips:
        chain: list[str] = []
        on_chain: set[str] = set()
        cur: Any = start
        while cur and cur not in done:
            if not isinstance(cur, str) or cur not in clips or cur in on_chain:
                raise _bad("Missing or circular parent layer.")
            chain.append(cur)
            on_chain.add(cur)
            cur = clips[cur].get("parentId")
        done.update(chain)


def timeline_assets(data: dict[str, Any]) -> set[str]:
    return {r for c in data["clips"] for r in _asset_refs(c)}


def validate_timeline(data: Any, brand: str, project_id: str, asset_ids: set[str]) -> str:
    """Schema 3 exactly, schema 4 structurally. Returns which check applied."""
    if not isinstance(data, dict) or data.get("schema") not in (3, 4):
        raise _bad("Only timeline schema 3 and 4 are supported.", "unsupported_schema")
    check_shape(data)
    if len(stable(data).encode()) > MAX_JSON:
        raise StudioError(413, "timeline_too_large", "The timeline exceeds the size limit.")
    if data.get("brandId") != brand or data.get("id") != project_id:
        raise _bad("The timeline names another brand or project.", "identity_mismatch")
    if not data.keys() >= REQUIRED:
        missing = ", ".join(sorted(REQUIRED - data.keys()))
        raise _bad(f"The timeline is missing: {missing}.")
    if data["schema"] == 3:
        err = next(_v3().iter_errors(data), None)
        if err is not None:
            where = "/".join(str(p) for p in err.absolute_path)[:200]
            raise _bad(f"The timeline does not match schema 3 at '{where}'.")
    fps = data["fps"]
    if type(fps) not in (int, float) or not 1 <= fps <= 120:
        raise _bad("fps must be between 1 and 120.")
    if not (_int(data["width"], 16, 8192) and _int(data["height"], 16, 8192)):
        raise _bad("width and height must be whole numbers between 16 and 8192.")
    if not _int(data["revision"], 0, 1_000_000):
        raise _bad("revision must be a whole number.")
    scenes = _rows(data, "scenes", 1, 500)
    tracks = _rows(data, "tracks", 1, 100)
    clips = _rows(data, "clips", 0, 10_000)
    if any(not _int(s.get("duration"), 1, 1_000_000) for s in scenes.values()):
        raise _bad("Invalid scene duration.")
    for clip in clips.values():
        scene, track = clip.get("sceneId"), clip.get("trackId")
        if scene is not None and (not isinstance(scene, str) or scene not in scenes):
            raise _bad("A clip refers to a missing scene.")
        if not isinstance(track, str) or track not in tracks:
            raise _bad("A clip refers to a missing track.")
        if clip.get("track") != tracks[track].get("type"):
            raise _bad("A clip is on a track of another type.")
        if not _int(clip.get("start"), 0, 10**9) or not _int(clip.get("duration"), 1, 10**9):
            raise _bad("Invalid clip range.")
        if any(not isinstance(r, str) or r not in asset_ids for r in _asset_refs(clip)):
            raise _bad("The timeline uses an asset that is not registered.", "missing_asset")
    _check_parents(clips)
    return "schema3" if data["schema"] == 3 else "schema4_structural"
