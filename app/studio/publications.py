"""Scheduling approved posts and every change of a publication's state (docs/54-studio.md).

- One project goes to one account once: a partial unique index decides, not a check before it.
- What is posted is the approval's stored artifact. There is no text or media in a schedule
  request, so nothing can be posted that was not approved.
- An approval that ends takes its waiting posts with it (`release`), and the publisher checks it
  again in the transaction that allows the publish call.
- failed, missed and cancelled always mean "nothing was posted". When that is not certain the
  state is needs_review, and only a person who looked at the account ends it (`resolve`).

Lock order: project, approval, publication, job.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioJob,
    StudioMediaGrant,
    StudioPublication,
    StudioPublicationEvent,
    StudioSocialAccount,
)
from app.studio import jobs, projects
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.platforms import rules
from app.studio.settings import StudioSettings

KIND = "publish"
# Polls count as attempts of the job; the publication's own deadlines end it, not this number.
JOB_ATTEMPTS = 2000
PAST_TOLERANCE = timedelta(minutes=5)
MAX_AHEAD = timedelta(days=180)
OPEN = ("scheduled", "processing", "publishing")
NOTHING_POSTED = ("failed", "missed", "cancelled")


def add_event(
    db: AsyncSession, pub: uuid.UUID, event: str, actor: uuid.UUID | None = None, **details: Any
) -> None:
    db.add(StudioPublicationEvent(publication_id=pub, event=event, actor=actor, details=details))


def destination_of(artifact: dict[str, Any], account_id: uuid.UUID) -> dict[str, Any] | None:
    for d in artifact["destinations"]:
        if d["accountId"] == str(account_id):
            return dict(d)
    return None


def media_of(artifact: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    """Exactly what this destination sends: nothing else of the approval matters to it."""
    own = bool(d["media"]) or d["postType"] == "text"
    return {
        "destination": d,
        "video": None if own else artifact["video"],
        "cover": artifact["cover"] if d["postType"] in projects.VIDEO_TYPES else None,
    }


def slot(publish_at: datetime, studio: StudioSettings, now: datetime) -> tuple[datetime, datetime]:
    """(publish_at, expires_at). A slot in the past is refused, not sent at once."""
    if publish_at.tzinfo is None:
        raise StudioError(422, "timezone_required", "Give the time with its UTC offset.")
    publish_at = publish_at.astimezone(UTC)
    if publish_at < now - PAST_TOLERANCE:
        raise StudioError(422, "time_in_past", "This time has passed; choose a later one.")
    if publish_at > now + MAX_AHEAD:
        raise StudioError(422, "time_too_far", "Schedule at most 180 days ahead.")
    publish_at = max(publish_at, now)
    return publish_at, publish_at + timedelta(minutes=studio.STUDIO_PUBLISH_MAX_LATE_MINUTES)


def require_enabled(studio: StudioSettings) -> None:
    if not studio.STUDIO_PUBLISHING_ENABLED:
        raise StudioError(409, "publishing_disabled", "Publishing is switched off on this server.")


async def db_now(db: AsyncSession) -> datetime:
    now: datetime | None = await db.scalar(select(func.now()))
    assert now is not None
    return now


async def _enqueue(db: AsyncSession, pub: StudioPublication, actor: uuid.UUID | None) -> None:
    pub.attempts += 1
    job, _ = await jobs.submit(
        db,
        brand=pub.brand_id,
        kind=KIND,
        project_id=pub.project_id,
        payload={"publication": str(pub.id)},
        idempotency_key=f"{pub.id}:{pub.attempts}",
        created_by=actor,
        max_attempts=JOB_ATTEMPTS,
        run_after=pub.publish_at,
    )
    pub.job_id = job.id


async def _active_approval(
    db: AsyncSession, brand: str, project_id: str, approval_id: uuid.UUID
) -> StudioApproval:
    a = await db.scalar(
        select(StudioApproval)
        .where(
            StudioApproval.brand_id == brand,
            StudioApproval.project_id == project_id,
            StudioApproval.id == approval_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if a is None:
        raise StudioError(404, "approval_not_found", "Approval not found.")
    if a.status != "active" or hash_obj(a.artifact) != a.artifact_hash:
        raise StudioError(409, "approval_ended", "This approval is no longer valid; approve again.")
    return a


async def schedule(
    db: AsyncSession,
    studio: StudioSettings,
    brand: str,
    project_id: str,
    approval_id: uuid.UUID,
    slots: Sequence[tuple[uuid.UUID, datetime]],
    *,
    idempotency_key: str,
    actor: uuid.UUID,
) -> tuple[list[StudioPublication], bool]:
    """(publications, created): all of them or none."""
    require_enabled(studio)
    request_hash = hash_obj(
        {
            "project": project_id,
            "approval": str(approval_id),
            "slots": sorted([str(a), t.astimezone(UTC).isoformat()] for a, t in slots),
        }
    )
    if len({a for a, _ in slots}) != len(slots):
        raise StudioError(422, "duplicate_destination", "Each account can be used once.")
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('studio.schedule'), hashtext(:k))"),
        {"k": f"{brand}/{idempotency_key}"},
    )
    before = list(
        await db.scalars(
            select(StudioPublication)
            .where(
                StudioPublication.brand_id == brand,
                StudioPublication.idempotency_key == idempotency_key,
            )
            .order_by(StudioPublication.publish_at, StudioPublication.id)
        )
    )
    if before:
        if before[0].request_hash != request_hash:
            raise StudioError(409, "idempotency_conflict", "This key was used for another request.")
        return before, False
    p = await projects.get_project(db, brand, project_id, lock=True, active=True)
    approval = await _active_approval(db, brand, project_id, approval_id)
    if approval.revision != p.current_revision:
        raise StudioError(409, "approval_ended", "The project changed; approve it again.")
    now = await db_now(db)
    out: list[StudioPublication] = []
    for account_id, at in sorted(slots, key=lambda s: str(s[0])):
        d = destination_of(approval.artifact, account_id)
        if d is None:
            raise StudioError(409, "destination_not_approved", "This account was not approved.")
        account = await get_account(db, brand, account_id)
        if account.status != "connected":
            raise StudioError(409, "account_unavailable", f"Reconnect {account.username} first.")
        sent = media_of(approval.artifact, d)
        used = [sent["video"], sent["cover"], *d["media"]]
        await _refuse_archived(db, brand, project_id, {m["assetId"] for m in used if m})
        rules.check(d, sent["video"], sent["cover"])
        publish_at, expires_at = slot(at, studio, now)
        taken = await db.scalar(
            select(StudioPublication.status).where(
                StudioPublication.brand_id == brand,
                StudioPublication.project_id == project_id,
                StudioPublication.account_id == account_id,
                StudioPublication.status != "cancelled",
            )
        )
        if taken:  # the friendly answer; the unique index is what guarantees it
            raise _duplicate(account.username, taken)
        pub = StudioPublication(
            brand_id=brand,
            project_id=project_id,
            approval_id=approval.id,
            account_id=account_id,
            platform=account.platform,
            post_type=d["postType"],
            title=approval.artifact["title"],
            content_hash=hash_obj(sent),
            publish_at=publish_at,
            expires_at=expires_at,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            remote={},
            attempts=0,
            created_by=actor,
        )
        db.add(pub)
        await db.flush()
        await _enqueue(db, pub, actor)
        add_event(db, pub.id, "scheduled", actor, publish_at=publish_at.isoformat())
        out.append(pub)
    await db.flush()
    for pub in out:
        await db.refresh(pub)
    return sorted(out, key=lambda x: (x.publish_at, str(x.id))), True


async def _refuse_archived(db: AsyncSession, brand: str, pid: str, assets: set[str]) -> None:
    """A post is not planned with a file that retention took away."""
    a = StudioAsset
    gone = await db.scalar(
        select(a.id)
        .where(
            a.brand_id == brand, a.project_id == pid, a.id.in_(assets),
            a.quarantined_at.is_not(None),
        )
        .limit(1)
    )  # fmt: skip
    if gone is not None:
        raise StudioError(409, "asset_archived", "The video is archived; restore it first.")


def _duplicate(username: str, status: str) -> StudioError:
    return StudioError(
        409, "duplicate_publication",
        f"This project already has a post for {username} ({status}); reschedule or cancel it.",
    )  # fmt: skip


async def get_account(
    db: AsyncSession, brand: str, account_id: uuid.UUID, *, lock: bool = False
) -> StudioSocialAccount:
    q = select(StudioSocialAccount).where(
        StudioSocialAccount.brand_id == brand, StudioSocialAccount.id == account_id
    )
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    a = await db.scalar(q)
    if a is None:
        raise StudioError(404, "account_not_found", "This account is not connected here.")
    return a


async def get(
    db: AsyncSession, brand: str, pub_id: uuid.UUID, *, lock: bool = False
) -> StudioPublication:
    q = select(StudioPublication).where(
        StudioPublication.brand_id == brand, StudioPublication.id == pub_id
    )
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    pub = await db.scalar(q)
    if pub is None:
        raise StudioError(404, "publication_not_found", "Publication not found.")
    return pub


async def events(db: AsyncSession, pub_id: uuid.UUID) -> list[StudioPublicationEvent]:
    return list(
        await db.scalars(
            select(StudioPublicationEvent)
            .where(StudioPublicationEvent.publication_id == pub_id)
            .order_by(StudioPublicationEvent.id)
            .limit(500)
        )
    )


async def list_between(
    db: AsyncSession, brand: str, start: datetime, end: datetime, status: str | None, limit: int
) -> list[StudioPublication]:
    q = select(StudioPublication).where(
        StudioPublication.brand_id == brand,
        StudioPublication.publish_at >= start,
        StudioPublication.publish_at < end,
    )
    if status:
        q = q.where(StudioPublication.status == status)
    rows = await db.scalars(
        q.order_by(StudioPublication.publish_at, StudioPublication.id).limit(limit)
    )
    return list(rows)


async def stop_job(db: AsyncSession, job_id: uuid.UUID | None) -> None:
    if job_id is None:
        return
    await db.execute(
        update(StudioJob)
        .where(StudioJob.id == job_id, StudioJob.status == "queued")
        .values(status="cancelled", finished_at=func.now(), updated_at=func.now())
    )
    await db.execute(
        update(StudioJob)
        .where(StudioJob.id == job_id, StudioJob.status == "running")
        .values(cancel_requested=True)
    )


async def _drop_grants(db: AsyncSession, pub_id: uuid.UUID) -> None:
    await db.execute(delete(StudioMediaGrant).where(StudioMediaGrant.publication_id == pub_id))


async def end(
    db: AsyncSession,
    pub: StudioPublication,
    status: str,
    *,
    actor: uuid.UUID | None = None,
    code: str | None = None,
    message: str | None = None,
    **details: Any,
) -> None:
    """The one way into an end state. `pub` is locked by the caller."""
    pub.status = status
    pub.error_code = code
    pub.error = message[:500] if message else None
    pub.updated_at = func.now()
    await _drop_grants(db, pub.id)
    add_event(db, pub.id, status, actor, **({"code": code} if code else {}), **details)
    await db.flush()


async def cancel(
    db: AsyncSession, brand: str, pub_id: uuid.UUID, actor: uuid.UUID
) -> StudioPublication:
    pub = await get(db, brand, pub_id, lock=True)
    if pub.status == "cancelled":
        return pub
    if pub.status not in ("scheduled", "processing", "failed", "missed"):
        raise StudioError(
            409, "not_cancellable", f"The post is {pub.status}; it may already be visible."
        )
    await end(db, pub, "cancelled", actor=actor)
    await stop_job(db, pub.job_id)
    await db.refresh(pub)
    return pub


async def reschedule(
    db: AsyncSession,
    studio: StudioSettings,
    brand: str,
    pub_id: uuid.UUID,
    publish_at: datetime,
    actor: uuid.UUID,
) -> StudioPublication:
    """Move a waiting post, or try a failed or missed one again."""
    require_enabled(studio)
    seen = await get(db, brand, pub_id)
    await projects.get_project(db, brand, seen.project_id, lock=True, active=True)
    await _active_approval(db, brand, seen.project_id, seen.approval_id)
    pub = await get(db, brand, pub_id, lock=True)
    if pub.status not in ("scheduled", "failed", "missed"):
        raise StudioError(409, "not_reschedulable", f"The post is {pub.status}.")
    account = await get_account(db, brand, pub.account_id)
    if account.status != "connected":
        raise StudioError(409, "account_unavailable", f"Reconnect {account.username} first.")
    before = pub.status
    await stop_job(db, pub.job_id)
    pub.publish_at, pub.expires_at = slot(publish_at, studio, await db_now(db))
    pub.status, pub.error_code, pub.error = "scheduled", None, None
    pub.remote, pub.publishing_at, pub.updated_at = {}, None, func.now()
    await db.flush()
    await _enqueue(db, pub, actor)
    add_event(
        db, pub.id, "rescheduled", actor, before=before, publish_at=pub.publish_at.isoformat()
    )
    await db.flush()
    await db.refresh(pub)
    return pub


async def resolve(
    db: AsyncSession,
    brand: str,
    pub_id: uuid.UUID,
    actor: uuid.UUID,
    *,
    post_id: str | None,
    permalink: str | None,
) -> StudioPublication:
    """End needs_review: a verified post id, or "I looked and it is not there" (post_id None)."""
    pub = await get(db, brand, pub_id, lock=True)
    if pub.status != "needs_review":
        raise StudioError(409, "not_in_review", f"The post is {pub.status}.")
    if post_id is None:
        await end(
            db, pub, "failed", actor=actor, code="confirmed_not_posted",
            message="A person confirmed that nothing was posted.",
        )  # fmt: skip
    else:
        pub.post_id, pub.permalink = post_id, permalink
        pub.published_at = pub.publishing_at or await db_now(db)
        await end(db, pub, "published", actor=actor, confirmed_by_person=True, post_id=post_id)
    await db.refresh(pub)
    return pub


async def release(
    db: AsyncSession,
    ended: Sequence[uuid.UUID],
    actor: uuid.UUID | None,
    replacement: StudioApproval | None = None,
) -> list[uuid.UUID]:
    """Cancel the unsent posts of approvals that just ended; returns their ids. A new approval
    of the very same content for the same account takes a waiting post over instead."""
    if not ended:
        return []
    rows = list(
        await db.scalars(
            select(StudioPublication)
            .where(
                StudioPublication.approval_id.in_(ended),
                StudioPublication.status.in_(("scheduled", "processing", "failed", "missed")),
            )
            .order_by(StudioPublication.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    cancelled = []
    for pub in rows:
        if replacement is not None:
            d = destination_of(replacement.artifact, pub.account_id)
            if d and hash_obj(media_of(replacement.artifact, d)) == pub.content_hash:
                pub.approval_id = replacement.id
                add_event(db, pub.id, "approval_renewed", actor, approval=str(replacement.id))
                continue
        if pub.status in NOTHING_POSTED:
            continue
        await end(
            db, pub, "cancelled", actor=actor, code="approval_ended",
            message="The approved content changed or the approval was withdrawn.",
        )  # fmt: skip
        await stop_job(db, pub.job_id)
        cancelled.append(pub.id)
    await db.flush()
    return cancelled


async def watch(db: AsyncSession) -> dict[str, int]:
    """Periodic (scheduler): what the publisher could not do because it was not running."""
    late = list(
        await db.scalars(
            select(StudioPublication)
            .outerjoin(StudioJob, StudioJob.id == StudioPublication.job_id)
            .where(
                StudioPublication.status.in_(OPEN),
                # Not while a worker holds it: the worker applies the same deadline itself.
                (StudioJob.id.is_(None))
                | (StudioJob.status != "running")
                | (StudioJob.locked_until < func.now()),
                StudioPublication.expires_at < func.now() - timedelta(minutes=5),
            )
            .order_by(StudioPublication.id)
            .limit(200)
            .with_for_update(of=StudioPublication, skip_locked=True)
        )
    )
    count = {"missed": 0, "failed": 0, "needs_review": 0}
    now = await db_now(db)
    for pub in late:
        if pub.status == "publishing":
            assert pub.publishing_at is not None
            if now - pub.publishing_at < REVIEW_AFTER + timedelta(minutes=30):
                continue
            status, code, why = (
                "needs_review", "outcome_unknown", "Check the account: it may be posted.",
            )  # fmt: skip
        else:
            status, code, why = expired(pub)
        await end(db, pub, status, code=code, message=why)
        await stop_job(db, pub.job_id)
        count[status] += 1
    r = await db.execute(delete(StudioMediaGrant).where(StudioMediaGrant.expires_at < func.now()))
    return {**count, "grants_removed": jobs.rowcount(r)}


# How long a lost publish answer is looked for before a person is asked.
REVIEW_AFTER = timedelta(minutes=30)


def expired(pub: StudioPublication) -> tuple[str, str, str]:
    """(status, code, message) of a post whose time ran out before the publish call."""
    if pub.status == "scheduled":
        return "missed", "too_late", "The slot passed before the post could be sent."
    last = f" Last problem: {pub.error_code}." if pub.error_code else ""
    return "failed", "not_ready_in_time", f"It was not ready in time; nothing was posted.{last}"
