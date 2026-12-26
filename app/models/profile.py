"""Profile tables, schema `profile` (docs/53-profile.md, migration 0055).

- profiles  one row per profile: the owner's working `draft` and the `published` document the
            public page shows (null until first published). `version` increases on every draft
            save; a save naming an older version is refused (409), so two tabs never overwrite
            each other silently. `is_primary` marks the profile served at /profile.
- images    uploaded photos and logos, content-addressed (sha256) per profile; the bytes live
            at DATA_ROOT/profile-images/<handle>/<sha256>. Served publicly only while the
            published document refers to them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "profile"
HANDLE_RE = r"^[a-z0-9][a-z0-9-]{1,39}$"


class Profile(Base):
    __tablename__ = "profiles"
    __table_args__ = (
        CheckConstraint(f"handle ~ '{HANDLE_RE}'", name="handle"),
        CheckConstraint("version >= 1", name="version"),
        Index(
            "uq_profiles_primary", "is_primary", unique=True, postgresql_where=text("is_primary")
        ),
        {"schema": S},
    )

    handle: Mapped[str] = mapped_column(String(40), primary_key=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    draft: Mapped[dict[str, Any]] = mapped_column(JSONB)
    published: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    source: Mapped[str] = mapped_column(String(16), server_default=text("'new'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("core.users.id", ondelete="SET NULL")
    )


class ProfileImage(Base):
    __tablename__ = "images"
    __table_args__ = (
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256"),
        CheckConstraint(
            "content_type IN ('image/png', 'image/jpeg', 'image/webp', 'image/gif')", name="type"
        ),
        {"schema": S},
    )

    handle: Mapped[str] = mapped_column(
        String(40), ForeignKey(f"{S}.profiles.handle", ondelete="CASCADE"), primary_key=True
    )
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content_type: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
