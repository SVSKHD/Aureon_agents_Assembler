"""Job `publish`: drives one publication through its platform (app/studio/publications.py).

The publication row is the durable state; the job only decides when the next step runs. Every
step reads the row first, so a worker that takes over after a crash continues or, once the
publish call may have been sent, only looks for its result. The change to `publishing` is made
in one transaction that also checks the approval, the account, the deadline and this worker's
lease; without it no publish call is made.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta
from typing import Any

import anyio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioJob,
    StudioMediaGrant,
    StudioPublication,
    StudioSocialAccount,
)
from app.services.app_settings import cipher_for
from app.studio import publications as pubs
from app.studio.credentials import Tokens, unseal
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.platforms import platform_for
from app.studio.platforms.base import (
    AuthExpired,
    Http,
    NotPosted,
    Post,
    Posted,
    Ready,
    Rejected,
    Temporary,
    Uncertain,
)
from app.studio.projects import get_assets
from app.studio.run import Cancelled, JobRun, Outcome, RetryLater

log = get_logger("studio.publisher")

GRANT_TTL = timedelta(hours=3)
MEDIA_PATH = "/api/public/studio-media"
CONFIRM_S = 60


def grant_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Publisher:
    pub: StudioPublication
    account: StudioSocialAccount
    post: Post
    assets: dict[str, StudioAsset]

    def __init__(self, run: JobRun) -> None:
        self.run_ = run
        self.brand = run.job.brand_id
        self.id = uuid.UUID(str(run.job.payload["publication"]))

    # --- database steps -----------------------------------------------------------------

    async def _lock(self, db: AsyncSession, *expected: str) -> StudioPublication:
        """The publication, locked, while this worker still holds the job."""
        pub = await pubs.get(db, self.brand, self.id, lock=True)
        held = await db.scalar(
            select(StudioJob.id)
            .where(
                StudioJob.id == self.run_.job.id,
                StudioJob.lease_token == self.run_.job.lease_token,
                StudioJob.status == "running",
            )
            .with_for_update(read=True)
        )
        if held is None or (expected and pub.status not in expected):
            raise Cancelled
        return pub

    async def _end(self, status: str, code: str, message: str, *expected: str) -> Outcome:
        async with self.run_.maker() as db, db.begin():
            pub = await self._lock(db, *expected)
            await pubs.end(db, pub, status, code=code, message=message)
        log.warning("studio_publication_ended", id=str(self.id), status=status, code=code)
        return _outcome(status, code, message)

    async def _start(self) -> Outcome | None:
        async with self.run_.maker() as db, db.begin():
            seen = await pubs.get(db, self.brand, self.id)
            approval = await self._approval(db, seen.approval_id)
            pub = await self._lock(db)
            self.account = await pubs.get_account(db, self.brand, pub.account_id)
            now = await pubs.db_now(db)
            end: tuple[str, str, str] | None = None
            if pub.status not in pubs.OPEN:
                return _outcome(pub.status, pub.error_code, pub.error)
            if pub.status == "publishing":
                assert pub.publishing_at is not None
                if now - pub.publishing_at > pubs.REVIEW_AFTER:
                    end = _UNKNOWN
            elif now < pub.publish_at:
                left = int((pub.publish_at - now).total_seconds()) + 1
                raise RetryLater("not_due", "Waiting for its time.", left)
            elif now > pub.expires_at:
                end = pubs.expired(pub)
            elif not self.run_.studio.STUDIO_PUBLISHING_ENABLED:
                end = "failed", "publishing_disabled", "Publishing is switched off."
            elif approval is None:
                end = "failed", "approval_ended", "The approval is no longer valid."
            elif self.account.status != "connected":
                end = "failed", "reconnect_required", f"Reconnect {self.account.username}."
            elif pub.status == "scheduled":
                pub.status, pub.updated_at = "processing", func.now()
                pubs.add_event(db, pub.id, "processing")
            if end is not None:
                await pubs.end(db, pub, end[0], code=end[1], message=end[2])
                return _outcome(*end)
            artifact = (approval or await db.get_one(StudioApproval, pub.approval_id)).artifact
            await db.flush()
            await db.refresh(pub)
            self.pub = pub
            d = pubs.destination_of(artifact, pub.account_id)
            assert d is not None
            sent = pubs.media_of(artifact, d)
            wanted = [m for m in (sent["video"], sent["cover"], *d["media"]) if m]
            self.assets = await get_assets(
                db, self.brand, pub.project_id, sorted({m["assetId"] for m in wanted})
            )
        if any(self.assets[m["assetId"]].sha256 != m["sha256"] for m in wanted):
            raise StudioError(409, "asset_changed", "An approved file was replaced.")
        self.post = Post(
            destination=d,
            video=sent["video"],
            cover=sent["cover"],
            remote=dict(self.pub.remote),
            publishing_at=self.pub.publishing_at,
            save=self._save,
            media_url=self._media_url,
            read=self._read,
        )
        return None

    async def _approval(self, db: AsyncSession, approval_id: uuid.UUID) -> StudioApproval | None:
        """The approval while it is active and unaltered; it cannot end before we commit."""
        a = await db.scalar(
            select(StudioApproval)
            .where(StudioApproval.id == approval_id)
            .with_for_update(read=True)
        )
        valid = a is not None and a.status == "active" and hash_obj(a.artifact) == a.artifact_hash
        return a if valid else None

    async def _save(self) -> None:
        self.run_.check()
        async with self.run_.maker() as db, db.begin():
            pub = await self._lock(db, "processing", "publishing")
            pub.remote, pub.updated_at = dict(self.post.remote), func.now()
            for e in self.post.events:
                pubs.add_event(db, pub.id, **e)
            self.post.events.clear()

    async def _allow(self) -> Outcome | None:
        """processing -> publishing: the last check before the post can become visible."""
        async with self.run_.maker() as db, db.begin():
            seen = await pubs.get(db, self.brand, self.id)
            approval = await self._approval(db, seen.approval_id)
            pub = await self._lock(db, "processing")
            account = await pubs.get_account(db, self.brand, pub.account_id)
            now = await pubs.db_now(db)
            end: tuple[str, str, str] | None = None
            if approval is None:
                end = "failed", "approval_ended", "The approval is no longer valid."
            elif account.status != "connected":
                end = "failed", "reconnect_required", f"Reconnect {account.username}."
            elif now > pub.expires_at:
                end = pubs.expired(pub)
            if end is not None:
                await pubs.end(db, pub, end[0], code=end[1], message=end[2])
                return _outcome(*end)
            pub.status, pub.publishing_at, pub.updated_at = "publishing", now, now
            pub.remote = dict(self.post.remote)
            pubs.add_event(db, pub.id, "publishing")
        self.post.publishing_at = now
        return None

    async def _back(self, exc_code: str) -> None:
        """publishing -> processing: the platform certainly did not carry the call out."""
        async with self.run_.maker() as db, db.begin():
            pub = await self._lock(db, "publishing")
            pub.status, pub.publishing_at, pub.updated_at = "processing", None, func.now()
            pub.error_code = exc_code
            pubs.add_event(db, pub.id, "publish_refused", code=exc_code)

    async def _posted(self, p: Posted, found: bool) -> Outcome | None:
        """Record a visible post. Not tied to the lease: it is a fact, whoever learned it.
        None when a post found by its text already belongs to another publication."""
        async with self.run_.maker() as db, db.begin():
            pub = await pubs.get(db, self.brand, self.id, lock=True)
            if p.post_id and await db.scalar(
                select(StudioPublication.id).where(
                    StudioPublication.account_id == pub.account_id,
                    StudioPublication.post_id == p.post_id,
                    StudioPublication.id != pub.id,
                )
            ):
                if found:
                    return None
                log.error("studio_post_id_reused", id=str(self.id))
                p = Posted(None, p.permalink)
            if pub.status != "published":
                pub.post_id, pub.permalink = p.post_id, p.permalink
                pub.published_at = pub.publishing_at or await pubs.db_now(db)
                await pubs.end(db, pub, "published", post_id=p.post_id, reconciled=found)
        log.info("studio_published", id=str(self.id), platform=self.post.destination["platform"])
        return Outcome({"publication": "published", "post_id": p.post_id})

    async def _reconnect(self, code: str) -> None:
        async with self.run_.maker() as db, db.begin():
            a = await pubs.get_account(db, self.brand, self.account.id, lock=True)
            # Not when the person reconnected it meanwhile.
            if a.credentials_encrypted == self.account.credentials_encrypted:
                a.status, a.last_error_code, a.updated_at = "needs_reconnect", code, func.now()

    # --- media --------------------------------------------------------------------------

    async def _media_url(self, asset_id: str) -> str:
        token = secrets.token_urlsafe(32)
        async with self.run_.maker() as db, db.begin():
            await self._lock(db, "processing")
            db.add(
                StudioMediaGrant(
                    token_hash=grant_hash(token),
                    publication_id=self.id,
                    brand_id=self.brand,
                    project_id=self.pub.project_id,
                    asset_id=asset_id,
                    expires_at=await pubs.db_now(db) + GRANT_TTL,
                )
            )
        return f"{self.run_.studio.STUDIO_PUBLIC_BASE_URL}{MEDIA_PATH}/{token}"

    async def _read(self, asset_id: str, offset: int, length: int) -> bytes:
        self.run_.check()
        return await anyio.to_thread.run_sync(
            self.run_.files.read_part, self.assets[asset_id], offset, length
        )

    # --- the steps ----------------------------------------------------------------------

    async def run(self) -> Outcome:
        try:
            done = await self._start()
        except StudioError as exc:
            if exc.status >= 500:
                raise
            return await self._end("failed", exc.code, exc.message, "scheduled", "processing")
        if done is not None:
            return done
        platform = platform_for(self.pub.platform, self.run_.studio, Http(self.run_.transport))
        cipher = cipher_for(self.run_.settings)
        if self.pub.status == "publishing":
            try:
                tokens = unseal(cipher, self.account)
            except StudioError as exc:
                if exc.status >= 500:
                    raise
                return await self._end(*_UNKNOWN, "publishing")
            return await self._reconcile(platform, tokens)
        try:
            tokens = unseal(cipher, self.account)
            if not self.post.remote:  # once per attempt; later reads compare the file's identity
                for a in self.assets.values():
                    await anyio.to_thread.run_sync(self.run_.files.verify, a)
            step = await platform.prepare(self.post, self.account.external_id, tokens)
        except StudioError as exc:
            if exc.status >= 500:
                raise
            return await self._end("failed", exc.code, exc.message, "processing")
        except Temporary as exc:
            await self._again(exc)
        except AuthExpired as exc:
            await self._reconnect(exc.code)
            return await self._end(
                "failed", "reconnect_required", f"Reconnect the account ({exc.code}).", "processing"
            )
        except (Rejected, Uncertain) as exc:
            return await self._end("failed", exc.code, exc.message, "processing")
        if isinstance(step, Posted):
            out = await self._posted(step, found=True)
            return out or await self._end(*_UNKNOWN, "processing")
        if not isinstance(step, Ready):
            raise RetryLater(step.code, "Waiting for the platform.", step.delay_s)
        return await self._publish(platform, tokens)

    async def _again(self, exc: Temporary) -> None:
        n = self.post.remote["retries"] = int(self.post.remote.get("retries", 0)) + 1
        await self._save()
        async with self.run_.maker() as db, db.begin():
            (await self._lock(db, "processing")).error_code = exc.code
        raise RetryLater(
            exc.code, exc.message, exc.retry_after or min(30 * 2 ** min(n - 1, 5), 600)
        ) from None

    async def _publish(self, platform: Any, tokens: Tokens) -> Outcome:
        if (stop := await self._allow()) is not None:
            return stop
        try:
            posted = await platform.publish(self.post, self.account.external_id, tokens)
        except Temporary as exc:
            await self._back(exc.code)
            await self._again(exc)
        except AuthExpired as exc:
            await self._reconnect(exc.code)
            return await self._end(
                "failed", "reconnect_required", f"Reconnect the account ({exc.code}).", "publishing"
            )
        except Rejected as exc:
            return await self._end("failed", exc.code, exc.message, "publishing")
        except Uncertain as exc:
            async with self.run_.maker() as db, db.begin():
                pub = await self._lock(db, "publishing")
                pub.error_code = exc.code
                pubs.add_event(db, pub.id, "answer_lost", code=exc.code)
            raise RetryLater("confirming", "Looking for the post.", 30) from None
        out = await self._posted(posted, found=False)
        assert out is not None
        return out

    async def _reconcile(self, platform: Any, tokens: Tokens) -> Outcome:
        try:
            r = await platform.reconcile(self.post, self.account.external_id, tokens)
        except AuthExpired as exc:
            await self._reconnect(exc.code)
            return await self._end(*_UNKNOWN, "publishing")
        except (Temporary, Rejected, Uncertain) as exc:
            log.info("studio_confirm_failed", id=str(self.id), code=exc.code)
            r = None
        if isinstance(r, Posted) and (out := await self._posted(r, found=True)) is not None:
            return out
        if isinstance(r, NotPosted):
            if not r.repeatable:
                return await self._end("failed", r.code, r.message, "publishing")
            await self._back(r.code)
            raise RetryLater(r.code, r.message, 15)
        raise RetryLater("confirming", "Looking for the post.", CONFIRM_S)


_UNKNOWN = (
    "needs_review",
    "outcome_unknown",
    "The platform did not confirm the post. Look at the account, then say whether it is there.",
)


def _outcome(status: str, code: str | None, message: str | None) -> Outcome:
    ends = {"published": "succeeded", "missed": "failed"}
    return Outcome(
        {"publication": status}, status=ends.get(status, status), code=code, message=message
    )


async def run_publish(run: JobRun) -> Outcome:
    return await Publisher(run).run()
