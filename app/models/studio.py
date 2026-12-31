"""Spasta Studio tables, schema `studio` (docs/54-studio.md, migration 0059).

- brands           MotionDozze, SVSKHD, SevenHills Tirupati. Aquakart belongs to Aqua CRM and
                   is refused by a CHECK constraint.
- brand_grants     what each person may do for each brand. No grant = the brand does not exist
                   for that person, administrators included.
- social_accounts  a connected publishing destination of one brand (credentials encrypted).
- projects, assets, revisions   an imported or native project; revisions are immutable.
- approvals        binds one person's approval to exact media, text and destinations.
- jobs             leased background work (app/studio/jobs.py), claimed with SKIP LOCKED.
- publications     one approved project going to one account, with its own state machine
                   (app/studio/publications.py, migration 0060); publication_events is its history.
- creative_runs    one Claude job: why, its limits, and what it cost (migration 0061).
- posting_slots    the weekly times a brand plans to fill (migration 0062, as the next three).
- post_insights, account_insights   what the platforms reported, and when.
- weekly_reports   one report per brand and week, computed from those rows.
- library_items    media and templates a brand uses again, with their rights (migration 0066).
- content_rules    standing orders for new drafts, each with an end (migration 0067).
- content_items    videos found in production folders outside Studio (migration 0069), with the
                   schedule and the stage those folders give them (0070) and the project that
                   follows them (0071).
- content_sources  the last look at each production folder and render queue (migration 0070).
- media_copies     which file contents have a checked copy on another disk (migration 0068).
- media_grants     short-lived secret URLs a platform fetches approved media from.

Every child table repeats `brand_id` in its foreign key, so a row can never point at another
brand's project, revision, approval or account.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "studio"
IDENT_RE = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$"
SHA_RE = r"^[0-9a-f]{64}$"
CAPABILITIES = ("view", "edit", "approve", "publish", "connect")
ASSET_ROLES = (
    "original_video", "cover", "caption", "scene", "image", "narration", "music",
    "sound_effect", "model", "source", "export", "proxy", "other",
)  # fmt: skip
ASSET_ORIGINS = ("import", "upload", "generated", "render")
PLATFORMS = ("instagram", "youtube", "threads")
PUBLICATION_STATUSES = (
    "scheduled", "processing", "publishing", "published", "failed", "missed", "needs_review",
    "cancelled",
)  # fmt: skip
CREATIVE_KINDS = ("project", "parts", "files", "narration", "image")
LIBRARY_KINDS = (
    "footage", "image", "logo", "music", "sound_effect", "model", "blender", "motion", "other",
    "template",
)  # fmt: skip
RIGHTS = ("own", "licensed", "royalty_free", "public_domain", "cc_by", "generated")
TASK_STATUSES = ("working", "paused", "done", "failed", "cancelled")
CORRECTION_WAYS = ("rule", "person", "agent")
CORRECTION_STATES = ("open", "applied", "taken_back")
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled", "needs_review")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _user_fk() -> ForeignKey:
    return ForeignKey("core.users.id", ondelete="SET NULL")


def _now() -> Any:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class StudioBrand(Base):
    __tablename__ = "brands"
    __table_args__ = (
        CheckConstraint("id ~ '^[a-z][a-z0-9]{1,39}$' AND id NOT LIKE 'aqua%'", name="id"),
        CheckConstraint("retention_days BETWEEN 7 AND 3650", name="retention"),
        {"schema": S},
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # Archive a project's videos this long after its last post; null = only when asked.
    retention_days: Mapped[int | None] = mapped_column(SmallInteger)
    # The brand's narrator: {provider, voice_id, name, language}. Null = none chosen.
    voice: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()


class StudioBrandGrant(Base):
    __tablename__ = "brand_grants"
    __table_args__ = (
        CheckConstraint(
            "capabilities <@ ARRAY['view','edit','approve','publish','connect']::varchar[] "
            "AND 'view' = ANY(capabilities)",
            name="capabilities",
        ),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(
        ForeignKey("studio.brands.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("core.users.id", ondelete="CASCADE"), primary_key=True
    )
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(String(16)))
    granted_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()


class StudioSocialAccount(Base):
    __tablename__ = "social_accounts"
    __table_args__ = (
        CheckConstraint(_in("platform", PLATFORMS), name="platform"),
        CheckConstraint(
            "status IN ('connected','needs_reconnect','disconnected')", name="status"
        ),
        # Credentials exist only while the account can be used.
        CheckConstraint(
            "status <> 'disconnected' OR credentials_encrypted IS NULL", name="credentials"
        ),
        UniqueConstraint("brand_id", "id", name="uq_social_accounts_brand_id_id"),
        # One external account belongs to one brand: its token can never serve another.
        Index(
            "uq_social_accounts_external", "platform", "external_id", unique=True,
            postgresql_where=text("status <> 'disconnected'"),
        ),
        {"schema": S},
    )  # fmt: skip

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("studio.brands.id", ondelete="RESTRICT"))
    platform: Mapped[str] = mapped_column(String(16))
    # Instagram: the professional account ID (what publishing uses), not the app-scoped one.
    external_id: Mapped[str] = mapped_column(String(128))
    username: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(20), server_default=text("'connected'"))
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String(80)), server_default=text("'{}'"))
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    # The next read of follower numbers; after a failure it is pushed back (app/studio/insights.py).
    insights_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    insights_failures: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    insights_error: Mapped[str | None] = mapped_column(String(64))
    connected_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    connected_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class StudioProject(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint(f"id ~ '{IDENT_RE}'", name="id"),
        CheckConstraint("state IN ('active','archived')", name="state"),
        CheckConstraint("current_revision >= 1", name="revision"),
        UniqueConstraint("brand_id", "folder", name="uq_projects_brand_id_folder"),
        Index("ix_projects_brand_updated", "brand_id", "updated_at"),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(
        ForeignKey("studio.brands.id", ondelete="RESTRICT"), primary_key=True
    )
    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    # The imported folder name under projects/<brand>/; null for a project created here.
    folder: Mapped[str | None] = mapped_column(String(100))
    import_hash: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), server_default=text("'active'"))
    current_revision: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    # Retention leaves this project alone.
    keep_media: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # topic, format, hook: what a person calls them, for comparing posts.
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    # {revision, note, by, at}: a person sent this revision back. Another one answers it.
    review: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


def _project_fk(name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["brand_id", "project_id"],
        ["studio.projects.brand_id", "studio.projects.id"],
        name=name,
        ondelete="RESTRICT",
    )


class StudioAsset(Base):
    """A registered file. Never overwritten: a replacement is a new asset with its own id."""

    __tablename__ = "assets"
    __table_args__ = (
        _project_fk("fk_assets_project"),
        CheckConstraint(f"id ~ '{IDENT_RE}'", name="id"),
        CheckConstraint(_in("role", ASSET_ROLES), name="role"),
        CheckConstraint(_in("origin", ASSET_ORIGINS), name="origin"),
        CheckConstraint(f"sha256 ~ '{SHA_RE}'", name="sha256"),
        CheckConstraint("bytes > 0", name="bytes"),
        # Nothing is deleted that was not archived before.
        CheckConstraint(
            "purged_at IS NULL OR (quarantined_at IS NOT NULL AND quarantined_at < purged_at)",
            name="purged",
        ),
        Index("ix_assets_sha256", "brand_id", "sha256"),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    # Relative to the Studio directory on the HDD.
    path: Mapped[str] = mapped_column(String(700))
    role: Mapped[str] = mapped_column(String(20))
    origin: Mapped[str] = mapped_column(String(16), server_default=text("'import'"))
    media_type: Mapped[str] = mapped_column(String(80))
    sha256: Mapped[str] = mapped_column(String(64))
    bytes: Mapped[int] = mapped_column(BigInteger)
    # The file these bytes were hashed from. Serving compares this instead of re-hashing.
    mtime_ns: Mapped[int] = mapped_column(BigInteger)
    inode: Mapped[int] = mapped_column(BigInteger)
    license: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    attribution: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    # Exports only: the visual hash of the revision they were rendered from.
    visual_hash: Mapped[str | None] = mapped_column(String(64))
    # Probe result, generation parameters, scene id…
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # Set while retention keeps the file under archive/ (app/studio/retention.py).
    quarantined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when retention removed the bytes; the row stays as the record of what was published.
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()

    @property
    def available(self) -> bool:
        """The file is in its place: neither archived nor removed."""
        return self.quarantined_at is None


class StudioLibraryItem(Base):
    """A file or a template to use again. A file is kept once per brand, whatever it is called, and
    never changes; a project uses it in place, without a copy."""

    __tablename__ = "library_items"
    __table_args__ = (
        CheckConstraint(_in("kind", LIBRARY_KINDS), name="kind"),
        CheckConstraint(_in("rights", RIGHTS), name="rights"),
        CheckConstraint("rights <> 'cc_by' OR attribution <> ''", name="attribution"),
        CheckConstraint(
            "(kind = 'template') = (template IS NOT NULL) AND "
            "(kind = 'template') = (path IS NULL) AND num_nulls(path, media_type, sha256, bytes, "
            "mtime_ns, inode) IN (0, 6)",
            name="content",
        ),
        UniqueConstraint("brand_id", "sha256", name="uq_library_items_brand_id_sha256"),
        Index("ix_library_items_brand_kind", "brand_id", "kind"),
        Index("ix_library_items_recipe", "brand_id", "recipe_key"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("studio.brands.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(120))
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(40)), server_default=text("'{}'"))
    path: Mapped[str | None] = mapped_column(String(700))
    media_type: Mapped[str | None] = mapped_column(String(80))
    sha256: Mapped[str | None] = mapped_column(String(64))
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    mtime_ns: Mapped[int | None] = mapped_column(BigInteger)
    inode: Mapped[int | None] = mapped_column(BigInteger)
    media: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # One scene with its clips and tracks; files are named slots (app/studio/templates.py).
    template: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    rights: Mapped[str] = mapped_column(String(16))
    license: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    attribution: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    # The last day it may be used in a new post.
    license_expires: Mapped[date | None] = mapped_column(Date)
    # Usable by the other Studio brands too.
    shared: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # Not offered any more. Projects that use it keep it.
    retired: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # A rendered animation: the .blend or script it was made from, and with which settings.
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio.library_items.id", ondelete="RESTRICT")
    )
    recipe: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    recipe_key: Mapped[str | None] = mapped_column(String(64))
    # The project and asset, or revision and scene, it came from.
    origin: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class StudioRevision(Base):
    __tablename__ = "revisions"
    __table_args__ = (
        _project_fk("fk_revisions_project"),
        CheckConstraint("number >= 1", name="number"),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    caption: Mapped[str] = mapped_column(Text, server_default=text("''"))
    video_asset_id: Mapped[str | None] = mapped_column(String(120))
    cover_asset_id: Mapped[str | None] = mapped_column(String(120))
    # The native timeline, or null for a flattened video.
    timeline: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    timeline_validation: Mapped[str] = mapped_column(String(32))
    # Frame ranges kept from a flattened source ({fps, segments, sourceSha256}).
    frame_edit: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # True when the picture or sound differs from the original video.
    render_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # {asset id: sha256} of everything this revision uses.
    asset_hashes: Mapped[dict[str, str]] = mapped_column(JSONB)
    # What a render depends on. Editing only text for the post keeps it, so nothing re-renders.
    visual_hash: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    note: Mapped[str] = mapped_column(String(300), server_default=text("''"))
    # The agent task that made it (studio.agent_tasks); null: a person.
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()


class StudioApproval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["brand_id", "project_id", "revision"],
            ["studio.revisions.brand_id", "studio.revisions.project_id", "studio.revisions.number"],
            name="fk_approvals_revision",
            ondelete="RESTRICT",
        ),
        CheckConstraint("status IN ('active','invalidated','withdrawn')", name="status"),
        CheckConstraint("(status = 'active') = (ended_at IS NULL)", name="ended"),
        UniqueConstraint("brand_id", "id", name="uq_approvals_brand_id_id"),
        Index(
            "uq_approvals_active", "brand_id", "project_id", unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        {"schema": S},
    )  # fmt: skip

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(String(40))
    project_id: Mapped[str] = mapped_column(String(120))
    revision: Mapped[int] = mapped_column(Integer)
    # Exactly what was approved: media hashes, title, caption and every destination's text.
    artifact: Mapped[dict[str, Any]] = mapped_column(JSONB)
    artifact_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'active'"))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    approved_at: Mapped[datetime] = _now()
    ended_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_reason: Mapped[str | None] = mapped_column(String(64))


class StudioJob(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(_in("status", JOB_STATUSES), name="status"),
        CheckConstraint("on_lease_loss IN ('retry','review')", name="lease_loss"),
        CheckConstraint("progress BETWEEN 0 AND 100", name="progress"),
        # A running job always has a lease, and only a running job has one.
        CheckConstraint(
            "(status = 'running') = (lease_token IS NOT NULL AND locked_until IS NOT NULL)",
            name="lease",
        ),
        UniqueConstraint("brand_id", "kind", "idempotency_key", name="uq_jobs_idempotency"),
        Index(
            "ix_jobs_due", "kind", "run_after", postgresql_where=text("status = 'queued'")
        ),
        Index("ix_jobs_running", "kind", postgresql_where=text("status = 'running'")),
        Index("ix_jobs_brand_created", "brand_id", "created_at"),
        {"schema": S},
    )  # fmt: skip

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("studio.brands.id", ondelete="RESTRICT"))
    project_id: Mapped[str | None] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(32))
    idempotency_key: Mapped[str] = mapped_column(String(160))
    # The same key with another request is a 409, never someone else's result.
    request_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), server_default=text("'queued'"))
    priority: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    run_after: Mapped[datetime] = _now()
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("3"))
    # What an expired lease means: run again, or a person must look (paid or external work).
    on_lease_loss: Mapped[str] = mapped_column(String(8), server_default=text("'retry'"))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    progress: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    lease_owner: Mapped[str | None] = mapped_column(String(80))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioCreativeRun(Base):
    """One paid creative job (Claude, or pictures by OpenAI) and its money. `reserved` and
    `started` runs count with their maximum, and so does an ended one whose cost was not
    reported; `not_run` costs nothing."""

    __tablename__ = "creative_runs"
    __table_args__ = (
        CheckConstraint(_in("kind", CREATIVE_KINDS), name="kind"),
        CheckConstraint("state IN ('reserved','started','ended')", name="state"),
        CheckConstraint(
            "outcome IN ('ok','error','unknown','not_run')", name="outcome"
        ),
        CheckConstraint("(state = 'ended') = (outcome IS NOT NULL)", name="ended"),
        CheckConstraint(
            "max_turns > 0 AND max_seconds > 0 AND max_cost_usd > 0", name="limits"
        ),
        CheckConstraint("cost_usd >= 0", name="cost"),
        Index("ix_creative_runs_brand_created", "brand_id", "created_at"),
        Index("ix_creative_runs_created", "created_at"),
        {"schema": S},
    )  # fmt: skip

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("studio.brands.id", ondelete="RESTRICT"))
    project_id: Mapped[str | None] = mapped_column(String(120))
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio.jobs.id", ondelete="RESTRICT"), unique=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    # Why a model was needed, in the words of the person who asked.
    reason: Mapped[str] = mapped_column(String(300))
    # What was asked: instructions, input assets, revision, and the parts with their keys.
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    model: Mapped[str] = mapped_column(String(64))
    max_turns: Mapped[int] = mapped_column(Integer)
    max_seconds: Mapped[int] = mapped_column(Integer)
    max_cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4))
    state: Mapped[str] = mapped_column(String(16), server_default=text("'reserved'"))
    outcome: Mapped[str | None] = mapped_column(String(16))
    # Null = not reported. Never written as 0 for an unknown cost.
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_write_tokens: Mapped[int | None] = mapped_column(BigInteger)
    response_model: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(64))
    # What the runner has counted so far: turns, tool calls, tokens. Null = nothing seen yet.
    activity: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioPublication(Base):
    """One approved project going to one account.

    scheduled -> processing (repeatable work: containers, uploads; nothing is visible)
              -> publishing (the one call that makes it visible may have been sent)
              -> published | needs_review
    failed, missed and cancelled mean that nothing was posted.
    """

    __tablename__ = "publications"
    __table_args__ = (
        _project_fk("fk_publications_project"),
        ForeignKeyConstraint(
            ["brand_id", "approval_id"],
            ["studio.approvals.brand_id", "studio.approvals.id"],
            name="fk_publications_approval",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["brand_id", "account_id"],
            ["studio.social_accounts.brand_id", "studio.social_accounts.id"],
            name="fk_publications_account",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_in("status", PUBLICATION_STATUSES), name="status"),
        CheckConstraint("expires_at > publish_at", name="expiry"),
        CheckConstraint("status <> 'published' OR published_at IS NOT NULL", name="published"),
        CheckConstraint("status <> 'publishing' OR publishing_at IS NOT NULL", name="publishing"),
        UniqueConstraint(
            "brand_id", "idempotency_key", "account_id", name="uq_publications_idempotency"
        ),
        # A project is posted to an account once, whatever two requests do at the same time.
        Index(
            "uq_publications_target", "brand_id", "project_id", "account_id", unique=True,
            postgresql_where=text("status <> 'cancelled'"),
        ),
        Index(
            "uq_publications_post", "account_id", "post_id", unique=True,
            postgresql_where=text("post_id IS NOT NULL"),
        ),
        Index("ix_publications_brand_publish_at", "brand_id", "publish_at"),
        Index(
            "ix_publications_open", "expires_at",
            postgresql_where=text("status IN ('scheduled','processing','publishing')"),
        ),
        {"schema": S},
    )  # fmt: skip

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(String(40))
    project_id: Mapped[str] = mapped_column(String(120))
    approval_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    platform: Mapped[str] = mapped_column(String(16))
    post_type: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200))
    # Hash of exactly what goes to this account (media, text, options) in the approval.
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'scheduled'"))
    publish_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Never posted after this, however long a worker or a token was unavailable.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str] = mapped_column(String(160))
    request_hash: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio.jobs.id", ondelete="SET NULL")
    )
    # What the platform gave us so far (container ids, upload session, video id).
    remote: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    publishing_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    post_id: Mapped[str | None] = mapped_column(String(128))
    permalink: Mapped[str | None] = mapped_column(String(500))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(500))
    insights_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    insights_failures: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    insights_error: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class StudioPublicationEvent(Base):
    __tablename__ = "publication_events"
    __table_args__ = (
        Index("ix_publication_events_publication", "publication_id", "id"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    publication_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio.publications.id", ondelete="CASCADE")
    )
    event: Mapped[str] = mapped_column(String(40))
    # Null = the worker.
    actor: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _now()


class StudioMediaGrant(Base):
    __tablename__ = "media_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["brand_id", "project_id", "asset_id"],
            ["studio.assets.brand_id", "studio.assets.project_id", "studio.assets.id"],
            name="fk_media_grants_asset",
            ondelete="CASCADE",
        ),
        CheckConstraint(f"token_hash ~ '{SHA_RE}'", name="token_hash"),
        Index("ix_media_grants_expires", "expires_at"),
        {"schema": S},
    )

    # SHA-256 of the secret in the URL; the secret itself is never stored.
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    publication_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio.publications.id", ondelete="CASCADE")
    )
    brand_id: Mapped[str] = mapped_column(String(40))
    project_id: Mapped[str] = mapped_column(String(120))
    asset_id: Mapped[str] = mapped_column(String(120))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StudioContentItem(Base):
    """A video (or its project) in a production folder outside Studio, as a scan found it. The
    files stay where they are and are never copied; what was known of a deleted one is kept."""

    __tablename__ = "content_items"
    __table_args__ = (
        CheckConstraint(f"video_sha256 ~ '{SHA_RE}'", name="video_sha256"),
        UniqueConstraint("brand_id", "source_key", name="uq_content_items_brand_id_source_key"),
        Index("ix_content_items_video", "brand_id", "video_sha256"),
        Index("ix_content_items_scheduled", "brand_id", "scheduled_at"),
        _project_fk("fk_content_items_project"),
        # A project follows one content at most.
        Index(
            "uq_content_items_project",
            "brand_id",
            "project_id",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("studio.brands.id", ondelete="RESTRICT"))
    # "<name of the folder in the settings>:<path below it>", the same in every scan.
    source_key: Mapped[str] = mapped_column(String(700))
    title: Mapped[str] = mapped_column(String(300))
    caption: Mapped[str] = mapped_column(Text, server_default=text("''"))
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    seconds: Mapped[float | None] = mapped_column(Float)
    # [{role, path, bytes, mtime_ns, sha256, available}]
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'"))
    files_left_out: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    video_sha256: Mapped[str | None] = mapped_column(String(64))
    # [{platform, post_id, url, published_at, status}]
    posts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'"))
    # [{platform, observed_at, metrics}] with the names of app/studio/platforms/insights.py
    readings: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'"))
    # The last scan did not find its folder any more.
    missing: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    first_seen_at: Mapped[datetime] = _now()
    last_seen_at: Mapped[datetime] = _now()
    # How far the folder's own production is (app/studio/campaign.py STAGES); null = not said.
    stage: Mapped[str | None] = mapped_column(String(20))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # [{platform, at, state, url, published_at, note}] as the folder's own publisher wrote it.
    # Studio never posts from this.
    schedule: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'"))
    # {series, brief, note, work, quality, youtube, backup, picture}
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    # The project that follows this content (app/studio/sync.py), and what it last took from it.
    project_id: Mapped[str | None] = mapped_column(String(120))
    synced: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))


class StudioContentSource(Base):
    """The last look at a production folder, or at a brand's render queue outside Studio."""

    __tablename__ = "content_sources"
    __table_args__ = ({"schema": S},)

    brand_id: Mapped[str] = mapped_column(
        ForeignKey("studio.brands.id", ondelete="RESTRICT"), primary_key=True
    )
    # The folder's name in the settings, or ":queue".
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    seen_at: Mapped[datetime] = _now()
    # False: the folder could not be read then; `status` is what was known before.
    available: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    status: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))


class StudioPostingSlot(Base):
    """A weekly posting time (IST) a brand plans to fill. It posts nothing by itself."""

    __tablename__ = "posting_slots"
    __table_args__ = (
        CheckConstraint(_in("platform", PLATFORMS), name="platform"),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday"),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(
        ForeignKey("studio.brands.id", ondelete="RESTRICT"), primary_key=True
    )
    platform: Mapped[str] = mapped_column(String(16), primary_key=True)
    # 0 = Monday.
    weekday: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    local_time: Mapped[time] = mapped_column(Time, primary_key=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()


class StudioMediaCopy(Base):
    """A file content in the backup folder (app/studio/backup.py). It belongs to no brand: two
    brands with the same file share the copy."""

    __tablename__ = "media_copies"
    __table_args__ = (
        CheckConstraint(f"sha256 ~ '{SHA_RE}'", name="sha256"),
        {"schema": S},
    )

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    bytes: Mapped[int] = mapped_column(BigInteger)
    copied_at: Mapped[datetime] = _now()
    # Last read back completely.
    checked_at: Mapped[datetime] = _now()
    # Last restored to the media disk as a test.
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(64))


class StudioContentRule(Base):
    """On these weekdays (IST), ask Claude for one new draft. It approves and posts nothing."""

    __tablename__ = "content_rules"
    __table_args__ = (
        CheckConstraint(
            "cardinality(weekdays) BETWEEN 1 AND 7 AND weekdays <@ "
            "ARRAY[0,1,2,3,4,5,6]::smallint[]",
            name="weekdays",
        ),
        CheckConstraint("max_usd > 0", name="max_usd"),
        UniqueConstraint("brand_id", "name", name="uq_content_rules_brand_id_name"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("studio.brands.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(120))
    instructions: Mapped[str] = mapped_column(Text)
    # 0 = Monday.
    weekdays: Mapped[list[int]] = mapped_column(ARRAY(SmallInteger))
    local_time: Mapped[time] = mapped_column(Time)
    ends_on: Mapped[date] = mapped_column(Date)
    model: Mapped[str | None] = mapped_column(String(64))
    # The most one draft may cost.
    max_usd: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # Whoever saved it last. Without their permission it does not run.
    authorized_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    # The day it was last tried, whatever came of it.
    last_day: Mapped[date | None] = mapped_column(Date)
    last_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio.jobs.id", ondelete="SET NULL")
    )
    last_error: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class StudioPostInsight(Base):
    """What the platform reported for a post at one time. A number it did not give is absent
    from `metrics`, never 0."""

    __tablename__ = "post_insights"
    __table_args__ = ({"schema": S},)

    publication_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio.publications.id", ondelete="CASCADE"), primary_key=True
    )
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, server_default=func.now()
    )
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)


class StudioAccountInsight(Base):
    """An account's numbers for some IST days: one day for the follower count as it was then,
    seven days for a report week."""

    __tablename__ = "account_insights"
    __table_args__ = (
        CheckConstraint("ends_on >= starts_on", name="days"),
        {"schema": S},
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio.social_accounts.id", ondelete="CASCADE"), primary_key=True
    )
    starts_on: Mapped[date] = mapped_column(Date, primary_key=True)
    ends_on: Mapped[date] = mapped_column(Date, primary_key=True)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)
    observed_at: Mapped[datetime] = _now()


class StudioWeeklyReport(Base):
    __tablename__ = "weekly_reports"
    __table_args__ = (
        CheckConstraint("extract(isodow FROM week_start) = 1", name="monday"),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(
        ForeignKey("studio.brands.id", ondelete="RESTRICT"), primary_key=True
    )
    # Monday, IST.
    week_start: Mapped[date] = mapped_column(Date, primary_key=True)
    report: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # Platforms publish numbers up to three days late; a final report is not computed again.
    final: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class StudioAgentTask(Base):
    """Work of an AI agent on one project (docs/59). It outlives the agent's own session: the
    steps and the checkpoint are what the next one starts from."""

    __tablename__ = "agent_tasks"
    __table_args__ = (
        _project_fk("fk_agent_tasks_project"),
        CheckConstraint(_in("status", TASK_STATUSES), name="status"),
        CheckConstraint(
            "(status IN ('done','failed','cancelled')) = (ended_at IS NOT NULL)", name="ended"
        ),
        Index("ix_agent_tasks_project", "brand_id", "project_id", "created_at"),
        Index("ix_agent_tasks_updated", "brand_id", "updated_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(String(40))
    project_id: Mapped[str] = mapped_column(String(120))
    agent: Mapped[str] = mapped_column(String(80))
    goal: Mapped[str] = mapped_column(String(2000))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'working'"))
    # The scenes it may change; null: the whole project.
    scene_ids: Mapped[list[str] | None] = mapped_column(JSONB)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'"))
    checkpoint: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    sessions: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    first_revision: Mapped[int] = mapped_column(Integer)
    # The newest revision the agent knows. The project's own may be newer: somebody else's work.
    last_revision: Mapped[int] = mapped_column(Integer)
    edits: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # {session number: tokens and cost as reported}. A number nobody reported is absent, never 0.
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    result: Mapped[str | None] = mapped_column(String(2000))
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    stopped_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
    seen_at: Mapped[datetime] = _now()
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def _task_fk() -> ForeignKey:
    return ForeignKey("studio.agent_tasks.id", ondelete="SET NULL")


class StudioProjectContext(Base):
    """One version of one section of what a project knows about itself. Rows never change."""

    __tablename__ = "project_context"
    __table_args__ = (
        _project_fk("fk_project_context_project"),
        CheckConstraint("version >= 1", name="version"),
        Index("ix_project_context_created", "brand_id", "created_at"),
        {"schema": S},
    )

    brand_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    section: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB)
    task_id: Mapped[uuid.UUID | None] = mapped_column(_task_fk())
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()


class StudioBrandContext(Base):
    __tablename__ = "brand_context"
    __table_args__ = (CheckConstraint("version >= 1", name="version"), {"schema": S})

    brand_id: Mapped[str] = mapped_column(
        ForeignKey("studio.brands.id", ondelete="RESTRICT"), primary_key=True
    )
    section: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()


class StudioCorrection(Base):
    """What somebody wanted corrected, in their words, and what became of it."""

    __tablename__ = "corrections"
    __table_args__ = (
        _project_fk("fk_corrections_project"),
        CheckConstraint(_in("how", CORRECTION_WAYS), name="how"),
        CheckConstraint(_in("state", CORRECTION_STATES), name="state"),
        Index("ix_corrections_project", "brand_id", "project_id", "created_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    brand_id: Mapped[str] = mapped_column(String(40))
    project_id: Mapped[str] = mapped_column(String(120))
    request: Mapped[str] = mapped_column(String(1000))
    # rule: understood by a program, no AI; person: done by hand; agent: done by an AI agent.
    how: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16), server_default=text("'applied'"))
    result: Mapped[str] = mapped_column(String(1000), server_default=text("''"))
    scene_id: Mapped[str | None] = mapped_column(String(120))
    revision: Mapped[int | None] = mapped_column(Integer)
    task_id: Mapped[uuid.UUID | None] = mapped_column(_task_fk())
    created_by: Mapped[uuid.UUID | None] = mapped_column(_user_fk())
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
