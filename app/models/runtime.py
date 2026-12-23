"""orch.control_requests: idempotency of runtime control requests (Phase 3, migration 0049).

One row per pause / resume / cancel / retry / reconcile request made through
/api/v1/runtime, keyed by (user, Idempotency-Key). A replay of the same request returns the
run as it is now and does not act again; the same key for another request is a 409. The rows
hold ids, the action and a request digest only. They go with their run (FK CASCADE).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

CONTROL_ACTIONS = ("pause", "resume", "cancel", "retry", "reconcile")


class OrchControlRequest(Base):
    __tablename__ = "control_requests"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_orch_control_requests_key"),
        CheckConstraint(
            "action IN (" + ",".join(f"'{a}'" for a in CONTROL_ACTIONS) + ")", name="action"
        ),
        CheckConstraint("length(request_digest) = 64", name="digest_len"),
        Index("ix_orch_control_requests_task", "task_id"),
        {"schema": "orch"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orch.tasks.id", ondelete="CASCADE"))
    step_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(16))
    request_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
