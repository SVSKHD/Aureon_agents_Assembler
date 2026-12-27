"""The publishing platforms by name."""

from __future__ import annotations

from app.studio.platforms.base import Http, Platform
from app.studio.platforms.meta import Instagram, Threads
from app.studio.platforms.youtube import YouTube
from app.studio.settings import StudioSettings


def platform_for(name: str, studio: StudioSettings, http: Http) -> Platform:
    if name == "instagram":
        return Instagram(studio, http)
    if name == "threads":
        return Threads(studio, http)
    if name == "youtube":
        return YouTube(studio, http)
    raise ValueError(f"unknown platform {name!r}")
