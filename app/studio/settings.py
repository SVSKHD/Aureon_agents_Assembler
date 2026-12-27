"""Spasta Studio settings, read from the same `.env` as app.core.config.

Kept out of `app/core/config.py` for the reason given in app/places/settings.py: that module is
in the integrity closure of a released built-in plugin, so changing it would stop the plugin.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class StudioSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Media on the HDD, relative to DATA_ROOT (never absolute, never outside it).
    STUDIO_DIR: str = Field(
        default="ai-storage/spasta-studio", pattern=r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$"
    )
    # No import, render or generated file is written below this much free space.
    STUDIO_MIN_FREE_GB: float = Field(default=50.0, ge=0)
    # One imported project folder, all registered files together.
    STUDIO_IMPORT_MAX_GB: float = Field(default=10.0, gt=0, le=200)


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
