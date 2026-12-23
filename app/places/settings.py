"""Places to Visit settings (docs/50-places.md), read from the same `.env` as app.core.config.

Kept out of `app/core/config.py` on purpose: that module is in the integrity closure of a
released built-in plugin (document.spreadsheet.text@1.0.0 imports it through
app/services/chat_attachments.py), and production records closure checksums once. Any byte
changed there would mark that plugin version `integrity_mismatch` and stop it running. Places
code reads its settings here instead; the variable names are the same environment variables.

`places_settings()` is the process's copy (cached; tests install their own with
`set_places_settings`). These are .env settings only: they are not in the admin settings
registry (app/services/app_settings.py), whose overlay is validated by the core Settings model.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.config import Settings


class PlacesSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Google Maps Platform key with Places API (New) enabled. Server-side only: never logged,
    # never returned. Unset = OpenStreetMap (Nominatim / Overpass) and Wikimedia Commons only.
    GOOGLE_MAPS_API_KEY: SecretStr | None = None
    # /trips/{id}/route may call the Routes API (computeRoutes) when this is on and the key is
    # set; otherwise (and on any failure) the haversine estimate.
    PLACES_ROUTES_ENABLED: bool = False
    # The free fallback: Nominatim (1 request/s across the app), Overpass, Wikidata/Commons.
    PLACES_OSM_ENABLED: bool = True
    # Identifying User-Agent for Nominatim, Overpass, Wikidata and Commons (their usage policies
    # require one). NOMINATIM_CONTACT (an e-mail or URL) is appended when set.
    NOMINATIM_USER_AGENT: str = "AureonAgentsAssembler/1.0 (self-hosted)"
    NOMINATIM_CONTACT: str = ""
    PLACES_HTTP_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=60)
    # POST /places/resolve and /places/search together, per user per minute.
    PLACES_RESOLVE_PER_MINUTE: int = Field(default=30, ge=1, le=600)
    # GET /api/v1/places/export requests per user per hour.
    PLACES_EXPORT_PER_HOUR: int = Field(default=5, ge=1, le=100)
    # Google content (everything but the place id) is kept at most this many days (Google
    # Maps Platform terms: 30), and refreshed on read once older than PLACES_GOOGLE_REFRESH_DAYS.
    PLACES_GOOGLE_CACHE_DAYS: int = Field(default=30, ge=1, le=30)
    PLACES_GOOGLE_REFRESH_DAYS: int = Field(default=28, ge=1, le=30)
    # Trip Assistant suggestion runs (which hold provider previews) are deleted after this.
    PLACES_SUGGESTION_RETENTION_DAYS: int = Field(default=30, ge=1, le=30)
    # The daily cache cleanup (scheduler timezone). Empty = off (not recommended with Google).
    PLACES_CLEANUP_CRON: str = "41 4 * * *"
    # The Trip Assistant: off until this is on, the person has consented and the action's own
    # switch is on (all checked before any model call).
    PLACES_AI_ENABLED: bool = False
    # The Trip Assistant's monthly budget (USD). 0 = every Trip Assistant model call is refused.
    # (Its own setting: AI_AGENT_BUDGETS_USD only accepts the budgets core config knows.)
    PLACES_AI_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0)
    # Models: "fast" = PLACES_AI_MODEL, else the fast model (AI_MODEL_FAST, else
    # AI_MODEL_ROUTER); "capable" = PLACES_AI_MODEL_CAPABLE, else AI_MODEL_MAIN.
    PLACES_AI_MODEL: str = ""
    PLACES_AI_MODEL_CAPABLE: str = ""
    # Trip Assistant runs per user per minute (all actions together).
    PLACES_AI_REQUESTS_PER_MINUTE: int = Field(default=10, ge=1, le=600)

    @property
    def google_maps_key(self) -> str:
        v = self.GOOGLE_MAPS_API_KEY
        raw = v.get_secret_value() if isinstance(v, SecretStr) else str(v or "")
        return raw.strip()

    def places_model(self, settings: Settings, tier: str) -> str:
        """The Trip Assistant's model for a tier: fast or capable."""
        if tier == "capable":
            return (self.PLACES_AI_MODEL_CAPABLE or "").strip() or settings.AI_MODEL_MAIN.strip()
        return (self.PLACES_AI_MODEL or "").strip() or settings.fast_model


_override: PlacesSettings | None = None


@lru_cache
def _env_places_settings() -> PlacesSettings:
    return PlacesSettings()


def places_settings() -> PlacesSettings:
    """This process's Places settings (.env, or what a test installed)."""
    return _override if _override is not None else _env_places_settings()


def set_places_settings(ps: PlacesSettings | None) -> None:
    """Install settings for places_settings() (None = back to .env)."""
    global _override
    _override = ps


def _dep() -> PlacesSettings:
    return places_settings()


# FastAPI: `settings: PlacesSettingsDep` in a route (resolved per request, so tests can swap it)
PlacesSettingsDep = Annotated[PlacesSettings, Depends(_dep)]
