"""Connected publishing accounts: connecting, disconnecting and keeping their logins alive."""

from __future__ import annotations

import contextlib
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.studio import StudioPublication, StudioSocialAccount
from app.services.app_settings import Cipher
from app.studio import publications as pubs
from app.studio.credentials import seal, unseal
from app.studio.errors import StudioError
from app.studio.platforms import platform_for
from app.studio.platforms.base import AuthExpired, Checked, Http, Identity, PlatformError
from app.studio.settings import StudioSettings

log = get_logger("studio.accounts")
# Long-lived Meta tokens last 60 days and can be renewed once they are a day old.
RENEW_BEFORE = timedelta(days=20)
GOOGLE_REVOKE = "https://oauth2.googleapis.com/revoke"


async def store(
    db: AsyncSession, cipher: Cipher, brand: str, platform: str, who: Identity, actor: uuid.UUID
) -> tuple[StudioSocialAccount, bool]:
    """(account, reconnected). One external account belongs to one brand at a time."""
    rows = list(
        await db.scalars(
            select(StudioSocialAccount)
            .where(
                StudioSocialAccount.platform == platform,
                StudioSocialAccount.external_id == who.external_id,
            )
            .order_by(StudioSocialAccount.updated_at.desc())
            .with_for_update()
        )
    )
    if any(a.brand_id != brand and a.status != "disconnected" for a in rows):
        raise StudioError(409, "account_in_use", "This account is connected to another brand.")
    a = next((x for x in rows if x.brand_id == brand), None)
    reconnected = a is not None
    if a is None:
        a = StudioSocialAccount(brand_id=brand, platform=platform, external_id=who.external_id)
        db.add(a)
    a.username = (who.username or who.external_id)[:128]
    a.credentials_encrypted = seal(cipher, a, who.tokens)
    a.scopes = [s[:80] for s in who.scopes]
    a.status, a.last_error_code, a.connected_by = "connected", None, actor
    a.connected_at = a.updated_at = func.now()
    a.token_expires_at = (
        await pubs.db_now(db) + timedelta(seconds=who.expires_in) if who.expires_in else None
    )
    try:
        await db.flush()
    except IntegrityError:  # another brand connected it at the same moment
        await db.rollback()
        raise StudioError(
            409, "account_in_use", "This account is connected to another brand."
        ) from None
    await db.refresh(a)
    return a, reconnected


async def check(
    db: AsyncSession,
    studio: StudioSettings,
    cipher: Cipher,
    http: Http,
    brand: str,
    account_id: uuid.UUID,
) -> tuple[StudioSocialAccount, Checked | None, str | None, str]:
    """(account, what it answered, error code, message): asks the platform whether the stored
    login works, without posting anything. A login the platform refuses needs a reconnect."""
    seen = await pubs.get_account(db, brand, account_id)
    if seen.status != "connected":
        raise StudioError(409, "account_unavailable", f"Reconnect {seen.username} first.")
    if not studio.platform_ready(seen.platform):
        raise StudioError(
            409, "platform_not_configured", f"{seen.platform} is not set up on this server."
        )
    tokens, sealed = unseal(cipher, seen), seen.credentials_encrypted
    platform, external_id = seen.platform, seen.external_id
    await db.commit()  # no transaction is open during the platform's calls
    found: Checked | None = None
    failed: PlatformError | None = None
    try:
        found = await platform_for(platform, studio, http).check(external_id, tokens)
    except PlatformError as exc:
        failed = exc
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        failed = PlatformError("invalid_answer", "The platform's answer was not understood.")
    a = await pubs.get_account(db, brand, account_id, lock=True)
    if a.credentials_encrypted != sealed:
        raise StudioError(409, "account_changed", "The account was changed meanwhile; try again.")
    a.last_error_code, a.updated_at = failed.code if failed else None, func.now()
    if isinstance(failed, AuthExpired):
        a.status = "needs_reconnect"
    await db.flush()
    await db.refresh(a)
    return a, found, failed.code if failed else None, failed.message if failed else ""


async def disconnect(
    db: AsyncSession, brand: str, account_id: uuid.UUID, actor: uuid.UUID
) -> tuple[StudioSocialAccount, str | None, list[uuid.UUID]]:
    """(account, its former credentials, cancelled posts). Waiting posts are cancelled; a post
    that is being sent must finish first."""
    rows = list(
        await db.scalars(
            select(StudioPublication)
            .where(
                StudioPublication.brand_id == brand,
                StudioPublication.account_id == account_id,
                StudioPublication.status.in_(pubs.OPEN),
            )
            .order_by(StudioPublication.id)
            .with_for_update()
        )
    )
    a = await pubs.get_account(db, brand, account_id, lock=True)
    if any(p.status != "scheduled" for p in rows):
        raise StudioError(409, "account_busy", "A post is being sent; try again in a few minutes.")
    for p in rows:
        await pubs.end(
            db, p, "cancelled", actor=actor, code="account_disconnected",
            message="The account was disconnected.",
        )  # fmt: skip
        await pubs.stop_job(db, p.job_id)
    former = a.credentials_encrypted
    a.status, a.credentials_encrypted, a.token_expires_at = "disconnected", None, None
    a.updated_at = func.now()
    await db.flush()
    await db.refresh(a)
    return a, former, [p.id for p in rows]


async def revoke(cipher: Cipher | None, a: StudioSocialAccount, former: str, http: Http) -> None:
    """Best effort. Google offers it; Instagram and Threads are removed in the app itself."""
    if a.platform != "youtube" or cipher is None:
        return
    held = StudioSocialAccount(
        brand_id=a.brand_id, platform=a.platform, external_id=a.external_id,
        username=a.username, status="connected", credentials_encrypted=former,
    )  # fmt: skip
    with contextlib.suppress(PlatformError, StudioError):
        token = unseal(cipher, held).refresh_token
        await http.request("POST", GOOGLE_REVOKE, data={"token": token or ""})


async def refresh_due(
    maker: async_sessionmaker[AsyncSession],
    studio: StudioSettings,
    cipher: Cipher | None,
    http: Http,
) -> dict[str, Any]:
    """Renew the tokens that end soon. A login the platform refuses is shown as
    needs_reconnect (and alerted); a temporary problem is tried again on the next run."""
    count = {"renewed": 0, "temporary": 0, "needs_reconnect": 0}
    async with maker() as db:
        due = list(
            await db.scalars(
                select(StudioSocialAccount).where(
                    StudioSocialAccount.status == "connected",
                    StudioSocialAccount.token_expires_at < func.now() + RENEW_BEFORE,
                    StudioSocialAccount.connected_at < func.now() - timedelta(days=1),
                )
            )
        )
    for seen in due:
        code: str | None = None
        lost = False
        new = None
        try:
            platform = platform_for(seen.platform, studio, http)
            new, seconds = await platform.refresh(unseal(cipher, seen))
        except AuthExpired as exc:
            code, lost = exc.code, True
        except (PlatformError, StudioError) as exc:
            code = exc.code
        except (KeyError, ValueError, TypeError):
            code = "invalid_answer"
        async with maker() as db, db.begin():
            a = await pubs.get_account(db, seen.brand_id, seen.id, lock=True)
            if a.credentials_encrypted != seen.credentials_encrypted:
                continue  # reconnected or disconnected meanwhile
            now = await pubs.db_now(db)
            lost = lost or (a.token_expires_at is not None and a.token_expires_at <= now)
            a.last_error_code, a.updated_at = code, func.now()
            if new is not None:
                assert cipher is not None
                a.credentials_encrypted = seal(cipher, a, new)
                a.token_expires_at = now + timedelta(seconds=seconds or 0)
                count["renewed"] += 1
            elif lost:
                a.status = "needs_reconnect"
                count["needs_reconnect"] += 1
            else:
                count["temporary"] += 1
        if code:
            log.warning("studio_token_refresh_failed", account=str(seen.id), code=code)
    return count
