"""Learning settings (docs/51-learning.md), read from the same `.env` as app.core.config.

Kept out of `app/core/config.py` for the same reason as app/places/settings.py: that module is
in the integrity closure of a released built-in plugin, so any byte changed there would mark it
`integrity_mismatch`. The variable names are ordinary environment variables.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.config import Settings


class LearningSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # The mentor (and later hints, feedback, generated exercises): off until this is on AND the
    # person has turned on "Allow AI assistance in Learning". Both are checked before any call.
    LEARNING_AI_ENABLED: bool = False
    # Monthly budget (USD) for every Learning model call. 0 = every call is refused.
    LEARNING_AI_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0)
    # The mentor's model. Empty = the fast model (AI_MODEL_FAST, else AI_MODEL_ROUTER).
    LEARNING_AI_MODEL: str = ""
    # Mentor turns per user per minute.
    LEARNING_AI_REQUESTS_PER_MINUTE: int = Field(default=12, ge=1, le=600)
    # Longest mentor answer (tokens). Spoken answers should be short.
    LEARNING_MENTOR_MAX_TOKENS: int = Field(default=900, ge=64, le=8000)

    def model(self, settings: Settings) -> str:
        return (self.LEARNING_AI_MODEL or "").strip() or settings.fast_model


_override: LearningSettings | None = None


@lru_cache(maxsize=1)
def _cached() -> LearningSettings:
    return LearningSettings()


def learning_settings() -> LearningSettings:
    return _override if _override is not None else _cached()


def set_learning_settings(s: LearningSettings | None) -> None:
    """Tests install their own (None restores the environment's)."""
    global _override
    _override = s


LearningSettingsDep = Annotated[LearningSettings, Depends(learning_settings)]
