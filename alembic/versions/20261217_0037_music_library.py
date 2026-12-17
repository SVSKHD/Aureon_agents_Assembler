"""Aureon Music: music.clients, api_keys, tracks, track_usage, render_jobs (docs/46-music.md).

Adds one new schema and five new tables. No existing table is changed, so a build that does
not know this revision keeps working.

Downgrade is refused while any track or render job exists: dropping the tables would lose the
licence evidence of every imported track. The audio files on disk are never touched by a
migration.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "music"


def _ts(name: str, *, now: bool = False, nullable: bool = True) -> sa.Column:  # type: ignore[type-arg]
    if now:
        return sa.Column(
            name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        )
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _jsonb(name: str, default: str) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        name, postgresql.JSONB(), server_default=sa.text(f"'{default}'::jsonb"), nullable=False
    )


def upgrade() -> None:
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")
    op.create_table(
        "clients",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        _jsonb("scopes", "[]"),
        sa.Column("rate_limit_per_minute", sa.Integer()),
        sa.Column("max_active_renders", sa.SmallInteger()),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_by", sa.Uuid()),
        _ts("created_at", now=True),
        _ts("updated_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_clients"),
        sa.UniqueConstraint("slug", name="uq_clients_slug"),
        sa.CheckConstraint("slug ~ '^[a-z][a-z0-9-]{1,62}$'", name="ck_clients_slug"),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["core.users.id"],
            name="fk_clients_created_by_users",
            ondelete="SET NULL",
        ),
        schema=S,
    )
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        _jsonb("scopes", "[]"),
        _ts("expires_at"),
        _ts("revoked_at"),
        _ts("last_used_at"),
        sa.Column("created_by", sa.Uuid()),
        _ts("created_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_api_keys"),
        sa.UniqueConstraint("prefix", name="uq_api_keys_prefix"),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["music.clients.id"],
            name="fk_api_keys_client_id_clients",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["core.users.id"],
            name="fk_api_keys_created_by_users",
            ondelete="SET NULL",
        ),
        schema=S,
    )
    op.create_index("ix_music_api_keys_client_id", "api_keys", ["client_id"], schema=S)

    op.create_table(
        "tracks",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("artist", sa.String(200), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("provider_track_id", sa.String(128)),
        sa.Column("source_url", sa.Text()),
        sa.Column("licence_name", sa.String(120), nullable=False),
        sa.Column("licence_url", sa.Text()),
        sa.Column(
            "licence_status", sa.String(16), server_default=sa.text("'unknown'"), nullable=False
        ),
        _jsonb("licence_evidence", "{}"),
        sa.Column("commercial_use", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "attribution_required", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("attribution_text", sa.Text()),
        _ts("licence_expires_at"),
        sa.Column("instrumental", sa.Boolean()),
        sa.Column("genre", sa.String(64)),
        _jsonb("moods", "[]"),
        _jsonb("categories", "[]"),
        _jsonb("tags", "[]"),
        sa.Column("bpm", sa.Numeric(6, 2)),
        sa.Column("energy", sa.Numeric(4, 3)),
        sa.Column("loudness_db", sa.Numeric(6, 2)),
        _jsonb("segments", "[]"),
        _jsonb("waveform", "[]"),
        _jsonb("analysis", "{}"),
        sa.Column(
            "analysis_version", sa.SmallInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("audio_format", sa.String(16)),
        sa.Column("codec", sa.String(32)),
        sa.Column("bitrate_kbps", sa.Integer()),
        sa.Column("sample_rate", sa.Integer()),
        sa.Column("channels", sa.SmallInteger()),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_path", sa.Text(), nullable=False),
        sa.Column("preview_path", sa.Text()),
        sa.Column("status", sa.String(16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("status_reason", sa.Text()),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("visibility", sa.String(16), server_default=sa.text("'shared'"), nullable=False),
        sa.Column("owner_client_id", sa.Uuid()),
        sa.Column("created_by_user", sa.Uuid()),
        sa.Column("created_by_client", sa.Uuid()),
        _ts("created_at", now=True),
        _ts("updated_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_tracks"),
        sa.UniqueConstraint("sha256", name="uq_tracks_sha256"),
        sa.UniqueConstraint("provider", "provider_track_id", name="uq_music_tracks_provider_ref"),
        sa.CheckConstraint(
            "status IN ('pending','ready','rejected','archived')", name="ck_tracks_status"
        ),
        sa.CheckConstraint(
            "licence_status IN ('allowed','prohibited','unknown')", name="ck_tracks_licence_status"
        ),
        sa.CheckConstraint("visibility IN ('shared','private')", name="ck_tracks_visibility"),
        sa.CheckConstraint(
            "energy IS NULL OR (energy >= 0 AND energy <= 1)", name="ck_tracks_energy"
        ),
        sa.CheckConstraint(
            "visibility = 'shared' OR owner_client_id IS NOT NULL", name="ck_tracks_owner"
        ),
        sa.ForeignKeyConstraint(
            ["owner_client_id"],
            ["music.clients.id"],
            name="fk_tracks_owner_client_id_clients",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_client"],
            ["music.clients.id"],
            name="fk_tracks_created_by_client_clients",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user"],
            ["core.users.id"],
            name="fk_tracks_created_by_user_users",
            ondelete="SET NULL",
        ),
        schema=S,
    )
    op.create_index("ix_music_tracks_owner_client_id", "tracks", ["owner_client_id"], schema=S)
    op.create_index("ix_music_tracks_status_provider", "tracks", ["status", "provider"], schema=S)

    op.create_table(
        "track_usage",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("track_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid()),
        sa.Column("job_id", sa.Uuid()),
        sa.Column("context", sa.String(32), nullable=False),
        sa.Column("external_ref", sa.String(128)),
        _ts("used_at", now=True),
        sa.PrimaryKeyConstraint("id", name="pk_track_usage"),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["music.tracks.id"],
            name="fk_track_usage_track_id_tracks",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["music.clients.id"],
            name="fk_track_usage_client_id_clients",
            ondelete="SET NULL",
        ),
        schema=S,
    )
    op.create_index(
        "ix_music_track_usage_client_used", "track_usage", ["client_id", "used_at"], schema=S
    )
    op.create_index(
        "ix_music_track_usage_track_used", "track_usage", ["track_id", "used_at"], schema=S
    )

    op.create_table(
        "render_jobs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), server_default=sa.text("'queued'"), nullable=False),
        sa.Column(
            "cancel_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("progress", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.SmallInteger(), server_default=sa.text("2"), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), server_default=sa.text("300"), nullable=False),
        sa.Column("spec", postgresql.JSONB(), nullable=False),
        sa.Column("track_id", sa.Uuid()),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error", sa.Text()),
        sa.Column("output_path", sa.Text()),
        sa.Column("output_size", sa.BigInteger()),
        sa.Column("output_sha256", sa.String(64)),
        _jsonb("output_probe", "{}"),
        _jsonb("delivery", "{}"),
        sa.Column("lease_owner", sa.String(64)),
        _ts("locked_until"),
        _ts("created_at", now=True),
        _ts("updated_at", now=True),
        _ts("started_at"),
        _ts("finished_at"),
        _ts("expires_at"),
        sa.PrimaryKeyConstraint("id", name="pk_render_jobs"),
        sa.UniqueConstraint("client_id", "idempotency_key", name="uq_music_render_jobs_idem"),
        sa.CheckConstraint(
            "status IN ('queued','running','succeeded','failed','cancelled','expired')",
            name="ck_render_jobs_status",
        ),
        sa.CheckConstraint("progress BETWEEN 0 AND 100", name="ck_render_jobs_progress"),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["music.clients.id"],
            name="fk_render_jobs_client_id_clients",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["music.tracks.id"],
            name="fk_render_jobs_track_id_tracks",
            ondelete="SET NULL",
        ),
        schema=S,
    )
    op.create_index(
        "ix_music_render_jobs_status_created", "render_jobs", ["status", "created_at"], schema=S
    )
    op.create_index(
        "ix_music_render_jobs_client_created", "render_jobs", ["client_id", "created_at"], schema=S
    )


def downgrade() -> None:
    bind = op.get_bind()
    # S is a module constant, not input.
    tracks = bind.scalar(sa.text(f"SELECT count(*) FROM {S}.tracks"))  # noqa: S608
    jobs = bind.scalar(sa.text(f"SELECT count(*) FROM {S}.render_jobs"))  # noqa: S608
    if tracks or jobs:
        raise RuntimeError(
            f"refusing to drop the music schema: {tracks} track(s) and {jobs} render job(s) "
            "exist; export their licence evidence first"
        )
    op.drop_table("render_jobs", schema=S)
    op.drop_table("track_usage", schema=S)
    op.drop_table("tracks", schema=S)
    op.drop_table("api_keys", schema=S)
    op.drop_table("clients", schema=S)
    op.execute(f"DROP SCHEMA IF EXISTS {S}")
