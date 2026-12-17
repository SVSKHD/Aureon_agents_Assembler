"""Vocabulary shared by every music module: API scopes, categories, providers, job kinds."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

# Scopes a music API key may carry. A client is granted a set; each key holds a subset.
SCOPES: Mapping[str, str] = MappingProxyType(
    {
        "music:read": "List and read tracks, categories, health and the client's own stats.",
        "music:preview": "Stream the low-bitrate preview of a track (HTTP Range).",
        "music:recommend": "Ask for track recommendations.",
        "music:render": "Submit, read and cancel the client's own render jobs.",
        "music:upload": "Upload or import licensed tracks (private to the client by default).",
        "music:write": "Edit metadata of tracks the client owns.",
        "music:delete": "Archive tracks the client owns.",
        "music:admin": "Manage every track (shared library), purge files, read global stats.",
    }
)
ALL_SCOPES: frozenset[str] = frozenset(SCOPES)
# What a typical consumer application (Aquakart) needs.
CONSUMER_SCOPES: frozenset[str] = frozenset(
    {"music:read", "music:preview", "music:recommend", "music:render"}
)

CATEGORIES: Mapping[str, str] = MappingProxyType(
    {
        "luxury": "Luxury",
        "corporate": "Corporate",
        "ambient": "Ambient",
        "cinematic": "Cinematic",
        "acoustic": "Acoustic",
        "chill": "Chill",
        "motivational": "Motivational",
        "upbeat": "Upbeat",
        "technology": "Technology",
        "nature-water": "Nature and water",
    }
)

# Built-in providers. Future providers are added in app/music/providers.py.
PROVIDERS: tuple[str, ...] = ("pixabay", "mixkit", "manual")

# Audio containers accepted for masters (validated by FFprobe, not by extension).
AUDIO_FORMATS: tuple[str, ...] = ("mp3", "wav", "flac", "ogg", "m4a")

# Usage contexts in music.track_usage.
USAGE_CONTEXTS: tuple[str, ...] = ("render", "selected", "recommended")

ANALYSIS_VERSION = 1
