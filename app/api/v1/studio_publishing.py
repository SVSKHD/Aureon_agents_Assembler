"""Studio publishing: accounts, publications and the two public routes (docs/54-studio.md).

    POST /brands/{b}/accounts/connect            connect  -> the platform's login page
    GET  /oauth/{platform}/callback              public   -> keeps the code, back to the app
    POST /brands/{b}/accounts/connect/complete   connect  -> stores the encrypted login
    POST /brands/{b}/accounts/{id}/check         connect  -> asks the platform, posts nothing
    GET  /publishing/setup                       admin    -> what each platform still needs
    GET  /api/public/studio-media/{token}        public   -> one approved file for one post

The login flow is described in app/studio/oauth.py. A media URL holds a random secret, works only
while its post is being prepared and at most three hours, and is redacted from the logs.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Header, Path, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from app.api.v1.public import Limited
from app.api.v1.studio import HIDDEN, FilesDep, Outside, ProjectId, StudioRoute
from app.auth.deps import AdminRequired, Current, DbSession
from app.core.config import Settings
from app.core.logging import get_logger
from app.models.studio import StudioAsset, StudioMediaGrant, StudioPublication
from app.schemas.studio import (
    StudioAccountCheckOut,
    StudioAccountOut,
    StudioCompleteOut,
    StudioConnectIn,
    StudioConnectOut,
    StudioDisconnectOut,
    StudioPlatformSetup,
    StudioPublicationOut,
    StudioPublicationWithEvents,
    StudioPublishingSetup,
    StudioPublishingStatus,
    StudioRescheduleIn,
    StudioResolveIn,
    StudioScheduleIn,
)
from app.services.app_settings import Cipher, cipher_for
from app.studio import accounts, oauth
from app.studio import publications as pubs
from app.studio.access import BrandContext, CanConnect, CanPublish, CanView
from app.studio.credentials import unseal
from app.studio.errors import StudioError
from app.studio.platforms import platform_for
from app.studio.platforms.base import AuthExpired, Http, PlatformError, Temporary, callback_url
from app.studio.publisher import grant_hash
from app.studio.settings import StudioSettingsDep

log = get_logger("studio.publishing")
router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
media_router = APIRouter(prefix="/public", tags=["public"], route_class=StudioRoute)
PlatformName = Literal["instagram", "threads", "youtube"]
PLATFORMS: tuple[PlatformName, ...] = ("instagram", "threads", "youtube")
CODE = re.compile(r"^[\x21-\x7e]{4,2048}$")


def _http(request: Request) -> Http:
    # Tests install a transport; production opens a fresh client per call.
    return Http(getattr(request.app.state, "studio_transport", None))


def _cipher(request: Request) -> Cipher:
    c = cipher_for(request.app.state.env_settings)
    if c is None:
        raise StudioError(503, "settings_key_missing", "SETTINGS_MASTER_KEY is not set.")
    return c


def _owner(ctx: BrandContext) -> oauth.Owner:
    return oauth.Owner(str(ctx.user_id), str(ctx.current.session.id), ctx.brand)


def _cookie(response: Response, settings: Settings, state: str | None) -> None:
    common: dict[str, Any] = {
        "path": oauth.COOKIE_PATH,
        "secure": settings.COOKIE_SECURE,
        "httponly": True,
        "samesite": "lax",
    }
    if state is None:
        response.delete_cookie(oauth.cookie_name(settings), **common)
    else:
        response.set_cookie(oauth.cookie_name(settings), state, max_age=oauth.TTL_S, **common)


def _platform_failure(exc: PlatformError) -> StudioError:
    if isinstance(exc, Temporary):
        return StudioError(503, exc.code, "The platform cannot be reached; try again.")
    return StudioError(409, exc.code, exc.message)


@router.get("/publishing", response_model=StudioPublishingStatus, openapi_extra=HIDDEN)
async def publishing_status(_: Current, studio: StudioSettingsDep) -> StudioPublishingStatus:
    """Whether publishing is switched on, and which platforms this server is set up for."""
    return StudioPublishingStatus(
        enabled=studio.STUDIO_PUBLISHING_ENABLED,
        platforms={p: studio.platform_ready(p) for p in PLATFORMS},
        max_late_minutes=studio.STUDIO_PUBLISH_MAX_LATE_MINUTES,
    )


@router.get("/publishing/setup", response_model=StudioPublishingSetup, openapi_extra=HIDDEN)
async def publishing_setup(
    _: AdminRequired, request: Request, studio: StudioSettingsDep
) -> StudioPublishingSetup:
    """What an administrator still has to set, and what to register with each platform."""
    return StudioPublishingSetup(
        enabled=studio.STUDIO_PUBLISHING_ENABLED,
        settings_key=cipher_for(request.app.state.env_settings) is not None,
        platforms=[
            StudioPlatformSetup(
                platform=p,
                ready=studio.platform_ready(p),
                missing=studio.platform_missing(p),
                callback_url=callback_url(studio, p) if studio.STUDIO_PUBLIC_BASE_URL else None,
                scopes=list(platform_for(p, studio, _http(request)).scopes),
            )
            for p in PLATFORMS
        ],
    )


# --- accounts ----------------------------------------------------------------------------------


@router.post(
    "/brands/{brand}/accounts/connect",
    response_model=StudioConnectOut,
    openapi_extra=HIDDEN,
    dependencies=[Outside],
)
async def connect_account(
    body: StudioConnectIn,
    ctx: CanConnect,
    db: DbSession,
    request: Request,
    response: Response,
    studio: StudioSettingsDep,
) -> StudioConnectOut:
    """Start connecting an account; open the returned address in this browser."""
    if not studio.platform_ready(body.platform):
        raise StudioError(
            409, "platform_not_configured", f"{body.platform} is not set up on this server."
        )
    _cipher(request)
    state = await oauth.begin(request.app.state.redis, _owner(ctx), body.platform)
    _cookie(response, request.app.state.settings, state)
    ctx.record(db, "account_connect_started", platform=body.platform)
    await db.commit()
    url = platform_for(body.platform, studio, _http(request)).authorize_url(state)
    return StudioConnectOut(authorize_url=url, expires_in=oauth.TTL_S)


@router.get("/oauth/{platform}/callback", include_in_schema=False)
async def oauth_callback(
    platform: PlatformName,
    request: Request,
    studio: StudioSettingsDep,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    """Where the platform sends the browser, without a Spasta session. Keeps the code for the
    login this browser started; the app then finishes it with a signed-in request."""
    settings: Settings = request.app.state.settings
    cookie = request.cookies.get(oauth.cookie_name(settings))
    if not oauth.same_state(cookie, state):
        outcome = "no_pending_login"
    elif error is not None:
        outcome = "access_denied"
    elif code is None or not CODE.match(code):
        outcome = "bad_callback"
    else:
        try:
            result = await oauth.record_return(
                request.app.state.redis, _cipher(request), str(state), platform, code
            )
            outcome = {"ok": "ready", "missing": "login_expired"}.get(result, "duplicate_callback")
        except Exception as exc:
            log.warning("studio_oauth_callback_failed", error=type(exc).__name__)
            outcome = "unavailable"
    log.info("studio_oauth_callback", platform=platform, outcome=outcome)
    resp = RedirectResponse(
        f"{studio.STUDIO_CONNECT_PAGE}?studio_connect={outcome}&platform={platform}",
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    return resp


@router.post(
    "/brands/{brand}/accounts/connect/complete",
    response_model=StudioCompleteOut,
    openapi_extra=HIDDEN,
    dependencies=[Outside],
)
async def complete_connection(
    ctx: CanConnect,
    db: DbSession,
    request: Request,
    response: Response,
    studio: StudioSettingsDep,
) -> StudioCompleteOut:
    """Finish the connection this person started for this brand in this browser session."""
    settings: Settings = request.app.state.settings
    state = request.cookies.get(oauth.cookie_name(settings))
    if not oauth.valid_state(state):
        raise StudioError(409, "no_pending_login", "Start connecting the account again.")
    cipher = _cipher(request)
    platform, code = await oauth.claim(request.app.state.redis, cipher, str(state), _owner(ctx))
    await db.commit()  # no transaction is open during the platform's calls
    try:
        who = await platform_for(platform, studio, _http(request)).connect(code)
    except (PlatformError, KeyError, ValueError, TypeError, IndexError) as exc:
        failed = exc if isinstance(exc, PlatformError) else Temporary("invalid_answer")
        ctx.record(db, "account_connect_failed", platform=platform, code=failed.code)
        await db.commit()
        raise _platform_failure(failed) from None
    account, again = await accounts.store(db, cipher, ctx.brand, platform, who, ctx.user_id)
    ctx.record(
        db, "account_connected", platform=platform, account=str(account.id),
        external_id=account.external_id, username=account.username, reconnected=again,
    )  # fmt: skip
    await db.commit()
    _cookie(response, settings, None)
    return StudioCompleteOut(account=StudioAccountOut.model_validate(account), reconnected=again)


@router.post(
    "/brands/{brand}/accounts/{account_id}/check",
    response_model=StudioAccountCheckOut,
    openapi_extra=HIDDEN,
    dependencies=[Outside],
)
async def check_account(
    account_id: uuid.UUID,
    ctx: CanConnect,
    db: DbSession,
    request: Request,
    studio: StudioSettingsDep,
) -> StudioAccountCheckOut:
    """Ask the platform whether this login still works. Reads only; nothing is posted."""
    a, found, code, message = await accounts.check(
        db, studio, _cipher(request), _http(request), ctx.brand, account_id
    )
    ctx.record(db, "account_checked", account=str(a.id), platform=a.platform, code=code)
    await db.commit()
    return StudioAccountCheckOut(
        ok=found is not None,
        code=code,
        message=message,
        username=found.username if found else None,
        quota_used=found.quota_used if found else None,
        quota_total=found.quota_total if found else None,
        account=StudioAccountOut.model_validate(a),
    )


@router.post(
    "/brands/{brand}/accounts/{account_id}/disconnect",
    response_model=StudioDisconnectOut,
    openapi_extra=HIDDEN,
)
async def disconnect_account(
    account_id: uuid.UUID, ctx: CanConnect, db: DbSession, request: Request
) -> StudioDisconnectOut:
    """Forget the login and cancel the account's waiting posts."""
    a, former, cancelled = await accounts.disconnect(db, ctx.brand, account_id, ctx.user_id)
    ctx.record(
        db, "account_disconnected", account=str(a.id), platform=a.platform,
        cancelled=[str(i) for i in cancelled],
    )  # fmt: skip
    await db.commit()
    if former:
        await accounts.revoke(cipher_for(request.app.state.env_settings), a, former, _http(request))
    return StudioDisconnectOut(account=StudioAccountOut.model_validate(a), cancelled=cancelled)


# --- publications ------------------------------------------------------------------------------


@router.post(
    "/brands/{brand}/projects/{project_id}/publications",
    response_model=list[StudioPublicationOut],
    status_code=201,
    openapi_extra=HIDDEN,
    dependencies=[Outside],
)
async def schedule(
    project_id: ProjectId,
    body: StudioScheduleIn,
    ctx: CanPublish,
    db: DbSession,
    studio: StudioSettingsDep,
) -> Any:
    """Schedule approved destinations, all or none. The approval holds the text and media."""
    rows, created = await pubs.schedule(
        db,
        studio,
        ctx.brand,
        project_id,
        body.approval_id,
        [(s.account_id, s.publish_at) for s in body.slots],
        idempotency_key=body.idempotency_key,
        actor=ctx.user_id,
    )
    if created:
        ctx.record(
            db, "publication_scheduled", project=project_id, approval=str(body.approval_id),
            publications={str(p.id): p.publish_at.isoformat() for p in rows},
        )  # fmt: skip
    await db.commit()
    return rows


@router.get(
    "/brands/{brand}/publications", response_model=list[StudioPublicationOut], openapi_extra=HIDDEN
)
async def list_publications(
    ctx: CanView,
    db: DbSession,
    start: datetime | None = None,
    end: datetime | None = None,
    status: Annotated[str | None, Query(pattern=r"^[a-z_]{4,16}$")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> Any:
    """Posts by slot. Without dates: from 30 days ago to 180 days ahead."""
    now = datetime.now(UTC)
    start, end = start or now - timedelta(days=30), end or now + timedelta(days=181)
    if start.tzinfo is None or end.tzinfo is None:
        raise StudioError(422, "timezone_required", "Give the times with their UTC offset.")
    return await pubs.list_between(db, ctx.brand, start, end, status, limit)


@router.get(
    "/brands/{brand}/publications/{publication_id}",
    response_model=StudioPublicationWithEvents,
    openapi_extra=HIDDEN,
)
async def get_publication(publication_id: uuid.UUID, ctx: CanView, db: DbSession) -> Any:
    """One post with its history."""
    p = await pubs.get(db, ctx.brand, publication_id)
    return {
        **StudioPublicationOut.model_validate(p).model_dump(),
        "events": await pubs.events(db, p.id),
    }


@router.post(
    "/brands/{brand}/publications/{publication_id}/cancel",
    response_model=StudioPublicationOut,
    openapi_extra=HIDDEN,
)
async def cancel_publication(publication_id: uuid.UUID, ctx: CanPublish, db: DbSession) -> Any:
    """Cancel a post that is certainly not visible yet."""
    p = await pubs.cancel(db, ctx.brand, publication_id, ctx.user_id)
    ctx.record(db, "publication_cancelled", publication=str(p.id), project=p.project_id)
    await db.commit()
    return p


@router.post(
    "/brands/{brand}/publications/{publication_id}/reschedule",
    response_model=StudioPublicationOut,
    openapi_extra=HIDDEN,
    dependencies=[Outside],
)
async def reschedule_publication(
    publication_id: uuid.UUID,
    body: StudioRescheduleIn,
    ctx: CanPublish,
    db: DbSession,
    studio: StudioSettingsDep,
) -> Any:
    """Move a waiting post, or try a failed or missed one again at a new time."""
    p = await pubs.reschedule(db, studio, ctx.brand, publication_id, body.publish_at, ctx.user_id)
    ctx.record(
        db, "publication_rescheduled", publication=str(p.id), project=p.project_id,
        publish_at=p.publish_at.isoformat(),
    )  # fmt: skip
    await db.commit()
    return p


@router.post(
    "/brands/{brand}/publications/{publication_id}/resolve",
    response_model=StudioPublicationOut,
    openapi_extra=HIDDEN,
)
async def resolve_publication(
    publication_id: uuid.UUID,
    body: StudioResolveIn,
    ctx: CanPublish,
    db: DbSession,
    request: Request,
    studio: StudioSettingsDep,
) -> Any:
    """End needs_review. "published" needs a post id, which is looked up on the account;
    "not_posted" states that you looked and it is not there, and allows a new attempt."""
    permalink = None
    if body.outcome == "published":
        p = await pubs.get(db, ctx.brand, publication_id)
        account = await pubs.get_account(db, ctx.brand, p.account_id)
        tokens = unseal(_cipher(request), account)
        await db.commit()
        try:
            found = await platform_for(p.platform, studio, _http(request)).lookup(
                str(body.post_id), account.external_id, tokens
            )
        except AuthExpired as exc:
            raise StudioError(409, "reconnect_required", exc.message) from None
        except PlatformError as exc:
            raise _platform_failure(exc) from None
        if found is None:
            raise StudioError(
                409, "post_not_found", "This account has no recent post with this id."
            )
        permalink = found.permalink
        taken = await db.scalar(
            select(StudioPublication.id).where(
                StudioPublication.account_id == p.account_id,
                StudioPublication.post_id == body.post_id,
                StudioPublication.id != p.id,
            )
        )
        if taken is not None:
            raise StudioError(409, "post_id_used", "This post belongs to another publication.")
    p = await pubs.resolve(
        db, ctx.brand, publication_id, ctx.user_id, post_id=body.post_id, permalink=permalink
    )
    ctx.record(
        db, "publication_resolved", publication=str(p.id), project=p.project_id,
        outcome=body.outcome, post_id=body.post_id,
    )  # fmt: skip
    await db.commit()
    return p


# --- media for the platforms -------------------------------------------------------------------


@media_router.get(
    "/studio-media/{token}",
    response_class=Response,
    include_in_schema=False,
    dependencies=[Limited],
)
async def studio_media(
    token: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{43}$")],
    db: DbSession,
    files: FilesDep,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    if_range: Annotated[str | None, Header()] = None,
) -> Response:
    """One approved file, while its post is being prepared."""
    asset = await db.scalar(
        select(StudioAsset)
        .join(
            StudioMediaGrant,
            (StudioMediaGrant.brand_id == StudioAsset.brand_id)
            & (StudioMediaGrant.project_id == StudioAsset.project_id)
            & (StudioMediaGrant.asset_id == StudioAsset.id),
        )
        .join(StudioPublication, StudioPublication.id == StudioMediaGrant.publication_id)
        .where(
            StudioMediaGrant.token_hash == grant_hash(token),
            StudioMediaGrant.expires_at > func.now(),
            StudioPublication.status.in_(("processing", "publishing")),
        )
    )
    if asset is None:
        raise StudioError(404, "not_found", "Not found.")
    await db.commit()
    return await anyio.to_thread.run_sync(files.serve, asset, range_header, if_range)
