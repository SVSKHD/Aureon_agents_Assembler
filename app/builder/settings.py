"""Dynamic Agent Builder settings (Phase 4), read from the same `.env` as app.core.config.

Kept out of `app/core/config.py` on purpose, as Places does (app/places/settings.py): that
module is in the integrity closure of a released built-in plugin, and changing a byte of it
would mark that plugin version `integrity_mismatch`.

`builder_settings()` is the process's copy (cached; tests install their own with
`set_builder_settings`).
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BuilderSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # The builder API (requirements, discovery, proposals). Off: every /api/v1/builder route
    # except GET /status answers 503 `builder_disabled`. Deterministic reuse needs no AI.
    BUILDER_ENABLED: bool = False
    # Builder AI (workflow design, plugin generation). Off: no builder model call is made,
    # whatever a request asks for; gaps come back as a structured report.
    BUILDER_AI_ENABLED: bool = False
    # Monthly cap (USD) of the `builder` budget. 0 = every builder model call is refused.
    BUILDER_AI_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0)
    # Model for builder calls. Empty = the gateway default (AI_MODEL_MAIN). Never a silent
    # provider change: builder calls go to the Claude gateway only.
    BUILDER_AI_MODEL: str = ""
    BUILDER_AI_MAX_OUTPUT_TOKENS: int = Field(default=8000, ge=256, le=32000)
    # Bounded design and generation loops (one model call per attempt).
    BUILDER_AI_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=5)
    # Model calls per user per day across the builder (duplicate prevention is separate).
    BUILDER_AI_CALLS_PER_DAY: int = Field(default=20, ge=0, le=500)
    # Requirement text, parameters and generated package limits.
    BUILDER_REQUIREMENT_MAX_CHARS: int = Field(default=4000, ge=100, le=20000)
    BUILDER_MAX_PARAMS: int = Field(default=32, ge=1, le=64)
    BUILDER_GENERATED_MAX_FILES: int = Field(default=8, ge=2, le=32)
    BUILDER_GENERATED_MAX_FILE_BYTES: int = Field(default=65536, ge=1024, le=262144)
    BUILDER_GENERATED_MAX_LINES: int = Field(default=1500, ge=50, le=20000)
    # Id namespace of generated plugins (never a built-in id).
    BUILDER_GENERATED_NAMESPACE: str = Field(default="gen", pattern=r"^[a-z][a-z0-9_]{1,15}$")
    # Id namespace of published builder workflows.
    BUILDER_WORKFLOW_NAMESPACE: str = Field(default="builder", pattern=r"^[a-z][a-z0-9_]{1,15}$")


@lru_cache(maxsize=1)
def _cached() -> BuilderSettings:
    return BuilderSettings()


_override: BuilderSettings | None = None


def builder_settings() -> BuilderSettings:
    return _override if _override is not None else _cached()


def set_builder_settings(value: BuilderSettings | None) -> None:
    """Install settings for this process (tests); None restores the `.env` copy."""
    global _override
    _override = value
