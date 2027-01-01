"""Spasta Studio settings, read from the same `.env` as app.core.config.

Kept out of `app/core/config.py` for the reason given in app/places/settings.py: that module is
in the integrity closure of a released built-in plugin, so changing it would stop the plugin.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SyncRule(BaseModel):
    """How finished videos of one production folder become projects."""

    model_config = ConfigDict(extra="forbid")

    # The project of the folder `reels/2027-01-01-0600` is `<prefix>2027-01-01-0600`.
    prefix: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
    # Noted with every file of a new project. A replaced file keeps the note of the old one.
    license: str = Field(default="", max_length=500)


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

    # One uploaded file.
    STUDIO_UPLOAD_MAX_GB: float = Field(default=2.0, gt=0, le=50)
    # A piece of an upload, and how many a browser sends side by side. Every request to a far
    # Cloudflare location costs half a second, so pieces sent one after another are slow however
    # fast the line is. The proxy in front must allow the piece (client_max_body_size, now 2 MB).
    STUDIO_UPLOAD_PIECE_MB: int = Field(default=2, ge=1, le=16)
    STUDIO_UPLOAD_PARALLEL: int = Field(default=4, ge=1, le=8)
    # Make a small editing copy of a new video that browsers play or seek badly.
    STUDIO_AUTO_PROXY: bool = True
    # The longest video Studio renders.
    STUDIO_RENDER_MAX_SECONDS: int = Field(default=900, ge=10, le=7200)
    # Draw native scenes and mix their sound here. Without the engine below: only what
    # docs/54-studio.md lists; everything else has to be delivered.
    STUDIO_COMPOSITOR_ENABLED: bool = False
    # The editor's own compositor (docs/58-studio-phase2.md): the built page, and the headless
    # Chromium that runs it. Both are in the image `studio-engine`. Empty = without it.
    STUDIO_ENGINE_DIR: str = Field(default="", pattern=r"^(/[^\x00]*)?$")
    STUDIO_ENGINE_BROWSER: str = Field(
        default="/usr/lib/chromium/chromium-headless-shell", pattern=r"^/[^\x00]+$"
    )
    # Chromium's inner sandbox. The worker's container drops every capability, so it cannot start
    # there; the container and a page without network are the boundary then.
    STUDIO_ENGINE_SANDBOX: bool = True
    # Draw motion graphics made of HTML (docs/60-studio-motion.md). The container `studio-motion`
    # does it; while that is away nothing is drawn. Works without STUDIO_COMPOSITOR_ENABLED.
    STUDIO_MOTION_ENABLED: bool = False
    # Hear when each word of a recording is said (docs/61-studio-speech.md): a folder with the
    # recogniser's packages and models, mounted into the worker. Empty = off.
    STUDIO_SPEECH_DIR: str = Field(default="", pattern=r"^(/[^\x00]*)?$")
    # Rendered pieces kept for the next export; the least recently used go first.
    STUDIO_CACHE_MAX_GB: float = Field(default=20.0, ge=0, le=1000)

    # Production folders outside Studio that a scan may read, per brand: {"motiondozze":
    # {"campaign": "/studio-content/motiondozze-campaign"}}. The worker needs them mounted
    # (deploy/compose.studio-content.yaml). The name stays when the path changes.
    STUDIO_CONTENT_ROOTS: dict[str, dict[str, str]] = Field(default_factory=dict)
    # Keep a project of every finished video of these folders, always with the newest video:
    # {"motiondozze": {"campaign": {"prefix": "mdz-", "license": "..."}}}. Empty = off. Videos are
    # copied into Studio's own directory; the folder itself is never written to.
    STUDIO_CONTENT_SYNC: dict[str, dict[str, SyncRule]] = Field(default_factory=dict)
    # How often the worker looks at their schedules and render queue. A changed folder is scanned
    # by itself. 0 = only when somebody asks.
    STUDIO_CONTENT_WATCH_SECONDS: int = Field(default=60, ge=0, le=86400)
    # The render queue outside Studio, with queues/<brand>/ and run/<brand>.json, to be shown.
    STUDIO_RENDER_QUEUE_DIR: str = Field(default="", pattern=r"^((/[^/\x00]+)+)?$")
    # Where programs outside Studio leave the numbers they read from the platforms, <brand>.json
    # (app/studio/numbers.py). Empty = none.
    STUDIO_NUMBERS_DIR: str = Field(default="", pattern=r"^((/[^/\x00]+)+)?$")

    # Nightly: remove leftovers of crashes, archive the videos of projects whose brand has a
    # retention time, and delete archived ones after STUDIO_QUARANTINE_DAYS.
    STUDIO_RETENTION_ENABLED: bool = False
    STUDIO_QUARANTINE_DAYS: int = Field(default=14, ge=7, le=365)

    # Archived videos are deleted for good only when each has a checked copy in the backup folder
    # and a restore from it was tested within three months.
    STUDIO_DELETE_NEEDS_BACKUP: bool = True

    # Nightly copy of the media to another disk (absolute path in the container). Empty = off. The
    # folder must hold the file .spasta-studio-backup, which a person creates.
    STUDIO_BACKUP_DIR: str = Field(default="", pattern=r"^(/[^\x00]*)?$")
    STUDIO_BACKUP_MIN_FREE_GB: float = Field(default=20.0, ge=0, le=10_000)
    STUDIO_BACKUP_GB_PER_RUN: float = Field(default=20.0, gt=0, le=2_000)
    STUDIO_BACKUP_MB_PER_S: float = Field(default=20.0, ge=1, le=1_000)

    # Creative Claude jobs, run by the isolated `studio-creative` container. Off by default, and
    # with a budget of 0 nothing can be started. Budgets are per calendar month (IST), in USD.
    STUDIO_CREATIVE_ENABLED: bool = False
    # Content rules: new drafts on chosen weekdays through the same jobs and budgets. A rule only
    # makes drafts; approving and scheduling stay with people.
    STUDIO_AUTOMATION_ENABLED: bool = False
    STUDIO_CREATIVE_BRAND_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0, le=10_000)
    STUDIO_CREATIVE_TOTAL_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0, le=10_000)
    # The most one job may be allowed to use.
    STUDIO_CREATIVE_MAX_USD: Decimal = Field(default=Decimal(5), gt=0, le=500)
    STUDIO_CREATIVE_MAX_TURNS: int = Field(default=80, ge=1, le=500)
    STUDIO_CREATIVE_MAX_MINUTES: int = Field(default=60, ge=1, le=360)
    # Models a person may choose; the first is the default.
    STUDIO_CREATIVE_MODELS: list[str] = Field(default=["opus", "sonnet"], min_length=1)
    # Pictures by OpenAI (OPENAI_API_KEY, priced in AI_MODEL_PRICES), per month, inside the creative
    # budgets above. 0 = off.
    STUDIO_IMAGE_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0, le=10_000)
    # The most one picture can cost at the largest size and quality. Reserved per picture; at 0
    # nothing can be made, because the provider has no cost limit of its own.
    STUDIO_IMAGE_MAX_USD_EACH: Decimal = Field(default=Decimal(0), ge=0, le=50)
    STUDIO_IMAGE_MODELS: list[str] = Field(
        default=["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"], min_length=1
    )
    # The MCP server in CREATIVE_MCP_CONFIG (.env.creative) that speaks text, e.g. "aiawaaz".
    # Empty = narration comes from uploads only.
    STUDIO_NARRATION_MCP: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,40}$")
    # Short texts (titles, captions) through Aureon's Claude gateway, per month. 0 = off.
    STUDIO_TEXT_BUDGET_USD: Decimal = Field(default=Decimal(0), ge=0, le=10_000)

    # Off = nothing can be scheduled and the worker calls no platform.
    STUDIO_PUBLISHING_ENABLED: bool = False
    # Where the browser and the platforms reach this API: OAuth callbacks and media downloads.
    STUDIO_PUBLIC_BASE_URL: str = ""
    # A post that could not go out within this time after its slot is missed, never sent late.
    STUDIO_PUBLISH_MAX_LATE_MINUTES: int = Field(default=60, ge=10, le=1440)
    # The page that finishes an account connection (?studio_connect=ready|<error code>).
    STUDIO_CONNECT_PAGE: str = Field(default="/dev/studio", pattern=r"^/[A-Za-z0-9/_-]*$")

    # Read views, reach, followers... of published posts every hour and write weekly reports.
    # It needs publishing on: only posts Studio published are read.
    STUDIO_INSIGHTS_ENABLED: bool = False

    STUDIO_INSTAGRAM_APP_ID: str = ""
    STUDIO_INSTAGRAM_APP_SECRET: SecretStr = SecretStr("")
    STUDIO_INSTAGRAM_API_VERSION: str = Field(default="v27.0", pattern=r"^v\d{2}\.\d$")
    STUDIO_THREADS_APP_ID: str = ""
    STUDIO_THREADS_APP_SECRET: SecretStr = SecretStr("")
    STUDIO_YOUTUBE_CLIENT_ID: str = ""
    STUDIO_YOUTUBE_CLIENT_SECRET: SecretStr = SecretStr("")

    @field_validator("STUDIO_CREATIVE_MODELS", "STUDIO_IMAGE_MODELS")
    @classmethod
    def _model_names(cls, v: list[str]) -> list[str]:
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,63}", m) for m in v):
            raise ValueError("model names or aliases, as `claude --model` takes them")
        return v

    @field_validator("STUDIO_CONTENT_ROOTS")
    @classmethod
    def _content_roots(cls, v: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        for brand, roots in v.items():
            for name, path in roots.items():
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                    raise ValueError("name a folder with lower-case letters, digits and -")
                if not re.fullmatch(r"(/[^/\x00]+)+", path) or ".." in path.split("/"):
                    raise ValueError("a folder is an absolute path")
                if "aqua" in f"{brand} {name} {path}".lower():
                    raise ValueError("Aquakart is not a Studio brand")
        return v

    @field_validator("STUDIO_PUBLIC_BASE_URL")
    @classmethod
    def _https_origin(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        parts = urlsplit(v)
        if v and (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError("must be an https origin without a path, e.g. https://example.org")
        return v

    def app_credentials(self, platform: str) -> tuple[str, str]:
        """(client id, secret) of the platform app; empty strings when not configured."""
        cid, secret = {
            "instagram": (self.STUDIO_INSTAGRAM_APP_ID, self.STUDIO_INSTAGRAM_APP_SECRET),
            "threads": (self.STUDIO_THREADS_APP_ID, self.STUDIO_THREADS_APP_SECRET),
            "youtube": (self.STUDIO_YOUTUBE_CLIENT_ID, self.STUDIO_YOUTUBE_CLIENT_SECRET),
        }[platform]
        return cid.strip(), secret.get_secret_value().strip()

    def platform_missing(self, platform: str) -> list[str]:
        """The names (never the values) of the settings that this platform still needs."""
        kind = "CLIENT" if platform == "youtube" else "APP"
        name = f"STUDIO_{platform.upper()}_{kind}"
        cid, secret = self.app_credentials(platform)
        have = {
            "STUDIO_PUBLIC_BASE_URL": self.STUDIO_PUBLIC_BASE_URL,
            f"{name}_ID": cid,
            f"{name}_SECRET": secret,
        }
        return [k for k, v in have.items() if not v]

    def platform_ready(self, platform: str) -> bool:
        return not self.platform_missing(platform)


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
