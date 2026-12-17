"""Aureon Music tables, schema `music` (docs/46-music.md).

- music.clients      an external application (Aquakart, ...) and its permissions
- music.api_keys     hashed, scoped API keys of a client (the key itself is never stored)
- music.tracks       the licensed library; masters live under DATA_ROOT/music/library
- music.track_usage  every time a client used a track (renders, picks), for recommendations
- music.render_jobs  asynchronous FFmpeg renders, claimed by the music worker
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "music"


class MusicClient(Base):
    __tablename__ = "clients"
    __table_args__ = (
        CheckConstraint("slug ~ '^[a-z][a-z0-9-]{1,62}$'", name="slug"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    # The scopes keys of this client may hold (app/music/scopes.py). A key's scopes are a subset.
    scopes: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # Requests per minute; None = MUSIC_RATE_PER_MINUTE.
    rate_limit_per_minute: Mapped[int | None] = mapped_column(Integer)
    # Active (queued + running) renders this client may have at once; None = the global default.
    max_active_renders: Mapped[int | None] = mapped_column(SmallInteger)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("core.users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MusicApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = ({"schema": S},)

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("music.clients.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(100))
    # The public part shown in lists ("amk_" + 8 chars); unique, safe to log.
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    # SHA-256 hex of the whole key. Keys carry 256 bits of randomness, so a fast hash is safe.
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("core.users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


TRACK_STATUSES = ("pending", "ready", "rejected", "archived")
LICENCE_STATUSES = ("allowed", "prohibited", "unknown")
VISIBILITIES = ("shared", "private")


class MusicTrack(Base):
    __tablename__ = "tracks"
    __table_args__ = (
        CheckConstraint("status IN ('pending','ready','rejected','archived')", name="status"),
        CheckConstraint(
            "licence_status IN ('allowed','prohibited','unknown')", name="licence_status"
        ),
        CheckConstraint("visibility IN ('shared','private')", name="visibility"),
        CheckConstraint("energy IS NULL OR (energy >= 0 AND energy <= 1)", name="energy"),
        CheckConstraint("visibility = 'shared' OR owner_client_id IS NOT NULL", name="owner"),
        Index("ix_music_tracks_status_provider", "status", "provider"),
        UniqueConstraint("provider", "provider_track_id", name="uq_music_tracks_provider_ref"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    title: Mapped[str] = mapped_column(String(200))
    artist: Mapped[str] = mapped_column(String(200))
    provider: Mapped[str] = mapped_column(String(32))  # pixabay | mixkit | manual | ...
    provider_track_id: Mapped[str | None] = mapped_column(String(128))
    source_url: Mapped[str | None] = mapped_column(Text)
    # --- licence ---
    licence_name: Mapped[str] = mapped_column(String(120))
    licence_url: Mapped[str | None] = mapped_column(Text)
    licence_status: Mapped[str] = mapped_column(String(16), server_default=text("'unknown'"))
    # {document_url, captured_at, evidence_sha256, reference, notes, rights_confirmed_by}
    licence_evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    commercial_use: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    attribution_required: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    attribution_text: Mapped[str | None] = mapped_column(Text)
    licence_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # --- musical metadata ---
    instrumental: Mapped[bool | None] = mapped_column(Boolean)
    genre: Mapped[str | None] = mapped_column(String(64))
    moods: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    categories: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    tags: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    bpm: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    energy: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    loudness_db: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    # [{start_ms, end_ms, duration_ms, score, label}]
    segments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    waveform: Mapped[list[float]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    analysis: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    analysis_version: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    # --- file ---
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    audio_format: Mapped[str | None] = mapped_column(String(16))  # mp3, wav, flac, ogg, m4a
    codec: Mapped[str | None] = mapped_column(String(32))
    bitrate_kbps: Mapped[int | None] = mapped_column(Integer)
    sample_rate: Mapped[int | None] = mapped_column(Integer)
    channels: Mapped[int | None] = mapped_column(SmallInteger)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    # Relative to DATA_ROOT: music/library/<sha[:2]>/<sha>.<ext>. Built from the hash only.
    storage_path: Mapped[str] = mapped_column(Text)
    # Relative to DATA_ROOT: music/previews/<id>.mp3 once the worker made it.
    preview_path: Mapped[str | None] = mapped_column(Text)
    # --- lifecycle and isolation ---
    status: Mapped[str] = mapped_column(String(16), server_default=text("'pending'"))
    status_reason: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    visibility: Mapped[str] = mapped_column(String(16), server_default=text("'shared'"))
    owner_client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("music.clients.id", ondelete="SET NULL"), index=True
    )
    created_by_user: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("core.users.id", ondelete="SET NULL")
    )
    created_by_client: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("music.clients.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MusicTrackUsage(Base):
    __tablename__ = "track_usage"
    __table_args__ = (
        Index("ix_music_track_usage_client_used", "client_id", "used_at"),
        Index("ix_music_track_usage_track_used", "track_id", "used_at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    track_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("music.tracks.id", ondelete="CASCADE"))
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("music.clients.id", ondelete="SET NULL")
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    context: Mapped[str] = mapped_column(String(32))  # render | selected | recommended
    external_ref: Mapped[str | None] = mapped_column(String(128))
    used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled", "expired")
ACTIVE_JOB_STATUSES = ("queued", "running")


class MusicRenderJob(Base):
    __tablename__ = "render_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','succeeded','failed','cancelled','expired')",
            name="status",
        ),
        CheckConstraint("progress BETWEEN 0 AND 100", name="progress"),
        UniqueConstraint("client_id", "idempotency_key", name="uq_music_render_jobs_idem"),
        Index("ix_music_render_jobs_status_created", "status", "created_at"),
        Index("ix_music_render_jobs_client_created", "client_id", "created_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("music.clients.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    # SHA-256 of the canonical request: the same key with a different body is a 409.
    request_digest: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'queued'"))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    progress: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("2"))
    timeout_seconds: Mapped[int] = mapped_column(Integer, server_default=text("300"))
    # The validated RenderRequest (app/schemas/music.py), as JSON.
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    track_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("music.tracks.id", ondelete="SET NULL")
    )
    error_code: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    # Relative to DATA_ROOT: music/renders/<job_id>/output.mp4. Temporary.
    output_path: Mapped[str | None] = mapped_column(Text)
    output_size: Mapped[int | None] = mapped_column(BigInteger)
    output_sha256: Mapped[str | None] = mapped_column(String(64))
    output_probe: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # {type: "signed_url"|"put", status, detail, delivered_at}
    delivery: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the output file is removed by cleanup (finished_at + MUSIC_RENDER_TTL_HOURS).
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
