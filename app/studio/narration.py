"""Narration in segments: which exist, and which still have to be spoken (docs/54-studio.md).

A segment is a piece of text with a voice. Its key is a fingerprint of both, kept with the sound
file that speaks it, so changing one sentence asks for one new file and nothing else. Where a file
comes from does not matter: a voice service through a creative job, or an upload.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from typing import Any

from app.models.studio import StudioAsset
from app.studio.documents import hash_obj
from app.studio.errors import StudioError


def spoken_text(text: str) -> str:
    """Spacing and Unicode form do not change how a text sounds."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def key_of(text: str, voice: dict[str, Any]) -> str:
    """The same for texts that sound the same."""
    spoken = spoken_text(text)
    who = [voice["provider"], voice["voice_id"], voice["language"]]
    return hash_obj(["narration", spoken, who])


def plan(
    segments: list[dict[str, Any]], brand_voice: dict[str, Any] | None,
    assets: Iterable[StudioAsset],
) -> list[dict[str, Any]]:  # fmt: skip
    """Each segment with its voice, key and the asset that speaks it (None = missing)."""
    spoken: dict[str, StudioAsset] = {}
    for a in assets:
        note = (a.meta or {}).get("narration")
        if a.role == "narration" and a.available and isinstance(note, dict):
            old = spoken.get(note["key"])
            if old is None or a.created_at > old.created_at:
                spoken[note["key"]] = a
    if len({s["id"] for s in segments}) != len(segments):
        raise StudioError(422, "duplicate_segment", "Every segment needs its own id.")
    out = []
    for s in segments:
        voice = s.get("voice") or brand_voice
        if voice is None:
            raise StudioError(409, "no_voice", "Choose the brand's voice first.")
        key = key_of(s["text"], voice)
        made = spoken.get(key)
        out.append(
            {
                "id": s["id"], "text": s["text"], "voice": voice, "key": key,
                "asset_id": made.id if made else None, "characters": len(spoken_text(s["text"])),
                "seconds": ((made.meta or {}).get("media") or {}).get("seconds") if made else None,
            }
        )  # fmt: skip
    return out


def note_of(segment: dict[str, Any]) -> dict[str, Any]:
    """What is kept with the sound file."""
    return {k: segment[k] for k in ("id", "text", "voice", "key")}
