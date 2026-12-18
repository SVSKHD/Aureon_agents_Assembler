"""Request and response schemas of the music API (/api/v1/music, docs/46-music.md).

These are the public contract for external applications. Every request model forbids unknown
fields. Storage paths, hashes of keys and internal lease fields never appear in a response.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.music.scopes import ALL_SCOPES, CATEGORIES, USAGE_CONTEXTS

IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
PROVIDER_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9 &/-]{0,39}$")


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _https_url(v: str | None) -> str | None:
    if v is None:
        return None
    parts = urlsplit(v)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("must be an https URL without credentials")
    if len(v) > 2048:
        raise ValueError("URL too long")
    return v


def _tags(v: list[str]) -> list[str]:
    out: list[str] = []
    for t in v:
        t = t.strip().lower()
        if not TAG_RE.match(t):
            raise ValueError(f"bad tag {t!r}")
        if t not in out:
            out.append(t)
    return out


def _categories(v: list[str]) -> list[str]:
    for c in v:
        if c not in CATEGORIES:
            raise ValueError(f"unknown category {c!r}; see GET /api/v1/music/categories")
    return list(dict.fromkeys(v))


# --- common --------------------------------------------------------------------------------


class Segment(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    score: float = Field(ge=0, le=1)
    label: str  # "intro" | "build" | "peak" | "outro" | "steady" | "full"


class HealthOut(BaseModel):
    status: Literal["ok", "degraded", "disabled"]
    enabled: bool
    database: bool
    storage: dict[str, Any]
    worker: dict[str, Any]
    queue: dict[str, int]


class CategoryOut(BaseModel):
    id: str
    label: str
    track_count: int


class CategoryList(BaseModel):
    items: list[CategoryOut]


# --- tracks --------------------------------------------------------------------------------


class LicenceEvidenceIn(_In):
    # The licence page or contract as it stood when the track was obtained.
    document_url: str | None = Field(default=None, max_length=2048)
    captured_at: datetime | None = None
    # SHA-256 of a stored copy of the licence page/contract, when one is kept.
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reference: str | None = Field(default=None, max_length=200)  # invoice/contract/licence ID
    notes: str | None = Field(default=None, max_length=2000)
    # For manual uploads: who confirmed the uploader holds the rights.
    rights_confirmed_by: str | None = Field(default=None, max_length=200)

    _u = field_validator("document_url")(_https_url)


class TrackMetadataIn(_In):
    """Metadata an admin or client supplies when uploading or importing a track."""

    title: str = Field(min_length=1, max_length=200)
    artist: str = Field(min_length=1, max_length=200)
    provider: str = Field(default="manual", pattern=PROVIDER_RE.pattern)
    provider_track_id: str | None = Field(default=None, max_length=128)
    source_url: str | None = Field(default=None, max_length=2048)
    licence_name: str | None = Field(default=None, max_length=120)
    licence_url: str | None = Field(default=None, max_length=2048)
    licence_status: Literal["allowed", "prohibited", "unknown"] = "unknown"
    licence_evidence: LicenceEvidenceIn = Field(default_factory=LicenceEvidenceIn)
    commercial_use: bool = False
    attribution_required: bool = True
    attribution_text: str | None = Field(default=None, max_length=1000)
    licence_expires_at: datetime | None = None
    # The uploader confirms they hold the rights (required for provider "manual").
    rights_confirmed: bool = False
    instrumental: bool | None = None
    genre: str | None = Field(default=None, max_length=64)
    moods: list[str] = Field(default_factory=list, max_length=12)
    categories: list[str] = Field(default_factory=list, max_length=10)
    tags: list[str] = Field(default_factory=list, max_length=30)
    bpm: float | None = Field(default=None, ge=20, le=300)
    energy: float | None = Field(default=None, ge=0, le=1)
    # Private tracks are visible to the uploading client only. Admin uploads default shared.
    visibility: Literal["shared", "private"] | None = None

    _u = field_validator("source_url", "licence_url")(_https_url)
    _t = field_validator("moods", "tags")(_tags)
    _c = field_validator("categories")(_categories)


class TrackImportIn(_In):
    """Admin-managed import: a file an administrator placed in DATA_ROOT/music/inbox, or an
    https URL on a host in MUSIC_IMPORT_HOSTS. Exactly one of the two."""

    inbox_file: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=2048)
    metadata: TrackMetadataIn

    _u = field_validator("url")(_https_url)

    @model_validator(mode="after")
    def _one_source(self) -> TrackImportIn:
        if (self.inbox_file is None) == (self.url is None):
            raise ValueError("give exactly one of inbox_file or url")
        return self


class TrackUpdateIn(_In):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    artist: str | None = Field(default=None, min_length=1, max_length=200)
    source_url: str | None = Field(default=None, max_length=2048)
    licence_name: str | None = Field(default=None, max_length=120)
    licence_url: str | None = Field(default=None, max_length=2048)
    licence_status: Literal["allowed", "prohibited", "unknown"] | None = None
    licence_evidence: LicenceEvidenceIn | None = None
    commercial_use: bool | None = None
    attribution_required: bool | None = None
    attribution_text: str | None = Field(default=None, max_length=1000)
    licence_expires_at: datetime | None = None
    instrumental: bool | None = None
    genre: str | None = Field(default=None, max_length=64)
    moods: list[str] | None = Field(default=None, max_length=12)
    categories: list[str] | None = Field(default=None, max_length=10)
    tags: list[str] | None = Field(default=None, max_length=30)
    bpm: float | None = Field(default=None, ge=20, le=300)
    energy: float | None = Field(default=None, ge=0, le=1)
    visibility: Literal["shared", "private"] | None = None
    status: Literal["ready", "archived"] | None = None  # admin only

    _u = field_validator("source_url", "licence_url")(_https_url)
    _t = field_validator("moods", "tags")(lambda v: None if v is None else _tags(v))
    _c = field_validator("categories")(lambda v: None if v is None else _categories(v))


class LicenceOut(BaseModel):
    name: str
    url: str | None
    status: str
    commercial_use: bool
    attribution_required: bool
    attribution_text: str | None
    expires_at: datetime | None
    evidence: dict[str, Any]
    # True only when every licence rule passes for commercial use (app/music/providers.py).
    eligible_for_commercial_use: bool
    problems: list[str]


class TrackOut(BaseModel):
    id: uuid.UUID
    title: str
    artist: str
    provider: str
    provider_track_id: str | None
    source_url: str | None
    licence: LicenceOut
    instrumental: bool | None
    genre: str | None
    moods: list[str]
    categories: list[str]
    tags: list[str]
    bpm: float | None
    energy: float | None
    loudness_db: float | None
    duration_ms: int | None
    audio_format: str | None
    codec: str | None
    bitrate_kbps: int | None
    sample_rate: int | None
    channels: int | None
    size_bytes: int
    sha256: str
    segments: list[Segment]
    waveform: list[float] | None = None  # only on GET /tracks/{id}
    status: str
    status_reason: str | None
    visibility: str
    owned_by_you: bool
    preview_url: str | None
    usage_count: int | None = None
    last_used_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class TrackPage(BaseModel):
    items: list[TrackOut]
    total: int
    page: int
    page_size: int


class TrackIngestOut(BaseModel):
    track: TrackOut
    # False when the same audio (same SHA-256) already existed: nothing new was stored.
    created: bool
    duplicate_of: uuid.UUID | None = None


class TrackFilters(BaseModel):
    """Query parameters of GET /tracks (built by the route from Query(...) values)."""

    q: str | None = None
    provider: str | None = None
    category: str | None = None
    mood: str | None = None
    genre: str | None = None
    instrumental: bool | None = None
    commercial_only: bool = False
    min_duration_s: float | None = None
    max_duration_s: float | None = None
    min_bpm: float | None = None
    max_bpm: float | None = None
    min_energy: float | None = None
    max_energy: float | None = None
    status: str | None = None  # default: ready only (admins may ask for others)
    sort: Literal["created", "title", "duration", "bpm", "energy", "usage"] = "created"
    order: Literal["asc", "desc"] = "desc"
    page: int = 1
    page_size: int = 20


class UsageIn(_In):
    """Optional: record that a track was used outside a render (e.g. picked manually)."""

    context: Literal["selected"] = "selected"
    external_ref: str | None = Field(default=None, max_length=128)


# --- recommendations ----------------------------------------------------------------------


class RecommendIn(_In):
    title: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    product_category: str | None = Field(default=None, max_length=200)
    caption: str | None = Field(default=None, max_length=2200)
    brand_tone: str | None = Field(default=None, max_length=200)
    mood: str | None = Field(default=None, max_length=100)
    categories: list[str] = Field(default_factory=list, max_length=10)
    target_duration_seconds: float = Field(default=10.0, ge=1, le=600)
    previously_used: list[uuid.UUID] = Field(default_factory=list, max_length=500)
    instrumental_only: bool = True
    commercial_only: bool = True
    exclude_recent: bool = True
    limit: int = Field(default=5, ge=1, le=10)
    use_ai: bool = False  # honoured only when MUSIC_RECOMMEND_AI is on

    _c = field_validator("categories")(_categories)


class RecommendationOut(BaseModel):
    rank: int
    score: float
    track: TrackOut
    segment: Segment
    reasons: list[str]


class RecommendOut(BaseModel):
    items: list[RecommendationOut]
    inferred_categories: list[str]
    inferred_moods: list[str]
    strategy: Literal["deterministic", "deterministic+ai"]
    excluded_recent: int


# --- rendering -----------------------------------------------------------------------------


class MediaInput(_In):
    url: str = Field(max_length=2048)
    # Seconds this image is shown (slideshows). None = the output duration split evenly.
    duration_seconds: float | None = Field(default=None, gt=0, le=600)

    _u = field_validator("url")(_https_url)


class MusicSpec(_In):
    track_id: uuid.UUID
    # Where to start in the track. None = the best segment for the output duration.
    start_seconds: float | None = Field(default=None, ge=0, le=7200)
    volume: float = Field(default=1.0, ge=0, le=2)
    fade_in_seconds: float = Field(default=0.5, ge=0, le=10)
    fade_out_seconds: float = Field(default=1.0, ge=0, le=10)
    loop: bool = True  # loop the track when it is shorter than the output
    # For mode "video": keep the source video's own audio and mix the music under it.
    mix_with_source: bool = False
    source_volume: float = Field(default=1.0, ge=0, le=2)


class OutputSpec(_In):
    width: int = Field(default=1080, ge=160, le=3840)
    height: int = Field(default=1920, ge=160, le=3840)
    fps: int = Field(default=30, ge=1, le=60)
    duration_seconds: float = Field(default=10.0, gt=0, le=600)
    fit: Literal["cover", "contain"] = "cover"
    background: str = Field(default="black", pattern=r"^(black|white|#[0-9a-fA-F]{6})$")
    crf: int = Field(default=23, ge=16, le=35)
    preset: Literal["ultrafast", "veryfast", "faster", "fast", "medium"] = "veryfast"
    audio_bitrate_kbps: int = Field(default=128, ge=32, le=128)

    @model_validator(mode="after")
    def _even(self) -> OutputSpec:
        if self.width % 2 or self.height % 2:
            raise ValueError("width and height must be even (yuv420p)")
        return self


class DeliverySpec(_In):
    """Default: a signed, temporary download URL. "put": the worker PUTs the MP4 to a
    pre-signed https URL on a host in MUSIC_DELIVERY_HOSTS (S3/R2/GCS style)."""

    type: Literal["signed_url", "put"] = "signed_url"
    url: str | None = Field(default=None, max_length=4096)
    content_type: Literal["video/mp4"] = "video/mp4"

    _u = field_validator("url")(_https_url)

    @model_validator(mode="after")
    def _url_for_put(self) -> DeliverySpec:
        if (self.type == "put") != (self.url is not None):
            raise ValueError("url is required for type 'put' and not allowed otherwise")
        return self


class RenderIn(_In):
    idempotency_key: str = Field(pattern=IDEMPOTENCY_RE.pattern)
    mode: Literal["image", "slideshow", "video"]
    images: list[MediaInput] = Field(default_factory=list, max_length=100)
    video: MediaInput | None = None
    music: MusicSpec | None = None  # None = a silent video
    output: OutputSpec = Field(default_factory=OutputSpec)
    delivery: DeliverySpec = Field(default_factory=DeliverySpec)
    # Refuse tracks not cleared for commercial use (default on; off only for internal drafts).
    commercial: bool = True
    external_ref: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _inputs_fit_mode(self) -> RenderIn:
        if self.mode == "image" and (len(self.images) != 1 or self.video is not None):
            raise ValueError("mode 'image' takes exactly one image and no video")
        if self.mode == "slideshow" and (len(self.images) < 2 or self.video is not None):
            raise ValueError("mode 'slideshow' takes two or more images and no video")
        if self.mode == "video" and (self.video is None or self.images):
            raise ValueError("mode 'video' takes one video and no images")
        if self.music is not None and self.music.mix_with_source and self.mode != "video":
            raise ValueError("mix_with_source applies to mode 'video' only")
        return self


class ProbeOut(BaseModel):
    duration_seconds: float
    width: int | None
    height: int | None
    fps: float | None
    video_codec: str | None
    pix_fmt: str | None
    audio_codec: str | None
    audio_profile: str | None
    sample_rate: int | None
    audio_bitrate_kbps: int | None
    format_name: str
    faststart: bool


class RenderOutputOut(BaseModel):
    url: str | None  # signed, temporary; None after expiry or for "put" delivery
    url_expires_at: datetime | None
    size_bytes: int | None
    sha256: str | None
    probe: ProbeOut | None


class JobOut(BaseModel):
    id: uuid.UUID
    status: str
    progress: int
    attempts: int
    max_attempts: int
    cancel_requested: bool
    mode: str
    track_id: uuid.UUID | None
    error_code: str | None
    error: str | None
    output: RenderOutputOut | None
    delivery: dict[str, Any]
    external_ref: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    expires_at: datetime | None


class JobAccepted(BaseModel):
    job: JobOut
    # False when the same idempotency key (and the same request) was already submitted.
    created: bool


# --- stats ---------------------------------------------------------------------------------


class StatsOut(BaseModel):
    scope: Literal["client", "global"]
    tracks: dict[str, Any]
    renders: dict[str, Any]
    usage: dict[str, Any]
    storage: dict[str, Any] | None  # global (admin) only


# --- admin: clients and keys (signed-in admin session + CSRF) -----------------------------


class ClientCreateIn(_In):
    slug: str = Field(pattern=SLUG_RE.pattern)
    name: str = Field(min_length=1, max_length=200)
    scopes: list[str] = Field(min_length=1)
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=10_000)
    max_active_renders: int | None = Field(default=None, ge=1, le=100)

    @field_validator("scopes")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - ALL_SCOPES)
        if unknown:
            raise ValueError(f"unknown scopes: {unknown}")
        return sorted(set(v))


class ClientUpdateIn(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    scopes: list[str] | None = None
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=10_000)
    max_active_renders: int | None = Field(default=None, ge=1, le=100)
    active: bool | None = None

    @field_validator("scopes")
    @classmethod
    def _known(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        unknown = sorted(set(v) - ALL_SCOPES)
        if unknown:
            raise ValueError(f"unknown scopes: {unknown}")
        return sorted(set(v))


class ClientOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    scopes: list[str]
    rate_limit_per_minute: int | None
    max_active_renders: int | None
    active: bool
    created_at: datetime
    updated_at: datetime


class ClientList(BaseModel):
    items: list[ClientOut]


class KeyCreateIn(_In):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] | None = None  # None = all of the client's scopes
    expires_in_days: int | None = Field(default=365, ge=1, le=3650)


class KeyOut(BaseModel):
    id: uuid.UUID
    client_id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime
    # Neither revoked nor expired: the key authenticates right now.
    active: bool = True


class KeyRegenerateIn(_In):
    # The replacement's lifetime from now; None keeps the old key's lifetime (365 if it had none).
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class KeyList(BaseModel):
    items: list[KeyOut]


class KeyCreatedOut(BaseModel):
    key: KeyOut
    # Shown exactly once. Store it in the client's secret store; Aureon keeps only its hash.
    api_key: str


USAGE_CONTEXT_VALUES = USAGE_CONTEXTS
