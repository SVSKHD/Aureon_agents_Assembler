"""Settings of the HDD artifact store (Phase 5 E; docs/platform/PHASE_5_ARTIFACT_STORE.md).

They live here, not in app/core/config.py: config.py is part of the locked closure of built-in
plugins (app/plugins/catalogue.lock.json), and production records each published plugin
version's closure checksum once. Any change to config.py would make those versions
non-executable (`integrity_mismatch`). The variables are read from the environment and `.env`
exactly like Settings.

`StoreConfig` is what app/artifacts/store.py works with: these settings plus the data disk
(DATA_ROOT and its marker) from the process Settings.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from app.core.config import Settings


class ArtifactStoreSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Off by default; with the HDD marker missing every read and write is refused (no fallback).
    ARTIFACT_STORE_ENABLED: bool = False
    ARTIFACT_STORE_ROOT: Path | None = None  # None: DATA_ROOT/ai-storage/artifacts
    ARTIFACT_STORE_QUOTA_MB_PER_AGENT: int = Field(default=5120, ge=1, le=10_000_000)
    ARTIFACT_STORE_MAX_OBJECT_MB: int = Field(default=512, ge=1, le=100_000)
    ARTIFACT_STORE_RETENTION_DAYS: int = Field(default=90, ge=1, le=3650)
    ARTIFACT_STORE_MIN_FREE_GB: float = Field(default=20.0, ge=0.0)
    # An upload still `writing` after this long is abandoned (its reservation is released).
    ARTIFACT_STORE_STALE_WRITE_HOURS: int = Field(default=6, ge=1, le=168)


@functools.lru_cache
def get_artifact_store_settings() -> ArtifactStoreSettings:
    return ArtifactStoreSettings()


@dataclass(frozen=True)
class StoreConfig:
    DATA_ROOT: Path
    data_marker_path: Path
    ARTIFACT_STORE_ENABLED: bool
    ARTIFACT_STORE_ROOT: Path | None
    ARTIFACT_STORE_QUOTA_MB_PER_AGENT: int
    ARTIFACT_STORE_MAX_OBJECT_MB: int
    ARTIFACT_STORE_RETENTION_DAYS: int
    ARTIFACT_STORE_MIN_FREE_GB: float
    ARTIFACT_STORE_STALE_WRITE_HOURS: int

    @property
    def artifact_store_root(self) -> Path:
        """ARTIFACT_STORE_ROOT, else DATA_ROOT/ai-storage/artifacts. Always on the HDD."""
        return self.ARTIFACT_STORE_ROOT or (self.DATA_ROOT / "ai-storage" / "artifacts")


def store_config(settings: Settings, store: ArtifactStoreSettings | None = None) -> StoreConfig:
    s = store or get_artifact_store_settings()
    return StoreConfig(
        DATA_ROOT=settings.DATA_ROOT,
        data_marker_path=settings.data_marker_path,
        ARTIFACT_STORE_ENABLED=s.ARTIFACT_STORE_ENABLED,
        ARTIFACT_STORE_ROOT=s.ARTIFACT_STORE_ROOT,
        ARTIFACT_STORE_QUOTA_MB_PER_AGENT=s.ARTIFACT_STORE_QUOTA_MB_PER_AGENT,
        ARTIFACT_STORE_MAX_OBJECT_MB=s.ARTIFACT_STORE_MAX_OBJECT_MB,
        ARTIFACT_STORE_RETENTION_DAYS=s.ARTIFACT_STORE_RETENTION_DAYS,
        ARTIFACT_STORE_MIN_FREE_GB=s.ARTIFACT_STORE_MIN_FREE_GB,
        ARTIFACT_STORE_STALE_WRITE_HOURS=s.ARTIFACT_STORE_STALE_WRITE_HOURS,
    )
