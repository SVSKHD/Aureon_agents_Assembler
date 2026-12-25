"""Storage Manager settings (docs/52-storage.md). Kept out of app/core/config.py because that
module is in the integrity closure of a released built-in plugin (see app/places/settings.py)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class StorageSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    STORAGE_MANAGER_DIR: Path = Path("/mnt/spasta-data/ai-storage/storage-manager")
    # Files are previewed only below this directory (the API has no view of the SSD anyway).
    STORAGE_PREVIEW_ROOT: Path = Path("/mnt/spasta-data")
    STORAGE_AGENT_MAX_AGE_SECONDS: int = Field(default=300, ge=30)
    STORAGE_PLAN_TTL_SECONDS: int = Field(default=600, ge=60, le=3600)


@lru_cache
def storage_settings() -> StorageSettings:
    return StorageSettings()


StorageSettingsDep = Annotated[StorageSettings, Depends(storage_settings)]
