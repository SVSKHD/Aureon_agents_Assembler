"""Spasta Studio settings, read from the same `.env` as app.core.config.

Kept out of `app/core/config.py` for the reason given in app/places/settings.py: that module is
in the integrity closure of a released built-in plugin, so changing it would stop the plugin.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends
from pydantic_settings import BaseSettings, SettingsConfigDict


class StudioSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # The B8 reference preview: ENV=dev/test only, never in production (app/studio/preview.py).
    STUDIO_DEV_PREVIEW_ENABLED: bool = False
    # Its private directory. No default: it must be chosen, and a disk that carries the
    # production marker (DATA_ROOT_MARKER) is refused.
    STUDIO_PREVIEW_ROOT: Path | None = None


_override: StudioSettings | None = None


@lru_cache
def _env_studio_settings() -> StudioSettings:
    return StudioSettings()


def studio_settings() -> StudioSettings:
    """This process's Studio settings (.env, or what a test installed)."""
    return _override if _override is not None else _env_studio_settings()


def set_studio_settings(ss: StudioSettings | None) -> None:
    """Install settings for studio_settings() (None = back to .env)."""
    global _override
    _override = ss


def _dep() -> StudioSettings:
    return studio_settings()


StudioSettingsDep = Annotated[StudioSettings, Depends(_dep)]
