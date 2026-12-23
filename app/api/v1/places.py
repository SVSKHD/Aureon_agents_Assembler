"""Places to Visit (docs/50-places.md; contract: the app's docs/places-api.md). Prefix
/api/v1/places. Trips and the Trip Assistant are in trips.py.

Session cookie on every route, CSRF on every write. Every row is the caller's own: another
account's id is 404, admins included. Errors are {"detail": {"code", "message", ...}}.
Creates carry a `client_id`; replaying one returns what the first request stored (201).
No routine route ever calls a model; resolve and search call a place provider only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.ui import ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.core.logging import get_logger
from app.models.places import Place
from app.places import links, pure
from app.places.providers import ProviderError, Providers, http_client, user_agent
from app.places.settings import PlacesSettings, PlacesSettingsDep
from app.schemas import places as s
from app.schemas.common import Page
from app.services import audit
from app.services import places as svc
from app.services.audit import ClientInfo

UI_MODULE = ui_module("places", label="Places", group="personal", icon="map-pin", order=33)
router = APIRouter(prefix="/v1/places", tags=["places"])
log = get_logger("api.places")

Limit = Annotated[int, Query(ge=1, le=500)]
Offset = Annotated[int, Query(ge=0)]
ERRORS: dict[int | str, dict[str, Any]] = {404: {}, 409: {}, 422: {}}
LOOKUP_ERRORS: dict[int | str, dict[str, Any]] = {400: {}, 422: {}, 424: {}, 429: {}}


def http_error(exc: svc.PlacesError | ProviderError) -> HTTPException:
    return HTTPException(exc.status, exc.detail())


async def run[T](work: Any) -> T:
    try:
        result: T = await work
        return result
    except (svc.PlacesError, ProviderError) as exc:
        raise http_error(exc) from None


async def limit(
    request: Request, user_id: uuid.UUID, per: int, window_s: int, bucket: str, what: str
) -> None:
    """A fixed window in Redis with Retry-After; fails open when Redis is down."""
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        return
    now = int(datetime.now(UTC).timestamp())
    key = f"rl:{bucket}:{user_id}:{now // window_s}"
    try:
        n = await redis.incr(key)
        if n == 1:
            await redis.expire(key, window_s + 10)
    except Exception as exc:  # pragma: no cover - Redis outage
        log.warning("places_rate_limit_unavailable", error=type(exc).__name__)
        return
    if n > per:
        raise HTTPException(
            429,
            {"code": "rate_limited", "message": f"at most {per} {what}"},
            headers={"Retry-After": str(window_s - now % window_s)},
        )


def providers_for(request: Request, settings: PlacesSettings, http: Any) -> Providers:
    return Providers(settings, http, getattr(request.app.state, "redis", None))


# --- providers, resolve, search ----------------------------------------------------------------


@router.get("/providers", response_model=s.PlaceProvidersOut)
async def providers(_: Current, settings: PlacesSettingsDep) -> s.PlaceProvidersOut:
    """Which place providers this server uses, and the attribution text to show."""
    return svc.providers_info(settings)


@router.post("/resolve", response_model=s.PlaceResolveOut, responses=LOOKUP_ERRORS)
async def resolve(
    body: s.PlaceResolveIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: PlacesSettingsDep,
) -> s.PlaceResolveOut:  # fmt: skip
    """A pasted Google Maps link → a preview (not saved). Short links are expanded by reading
    only their Location header (allow-listed hosts, public addresses, at most 5 hops); the
    Maps page itself is never fetched. 422 invalid_url / unsupported_url, 400
    url_not_allowed, 422 resolve_failed, 424 provider_not_configured / provider_unavailable
    with `detail.parsed` ({name, lat, lng, maps_url}) to prefill a manual place."""
    await limit(request, current.user.id, settings.PLACES_RESOLVE_PER_MINUTE, 60,
                "places-lookup", "lookups a minute")  # fmt: skip
    try:
        full = await links.expand(
            body.url, user_agent=user_agent(settings),
            timeout_s=settings.PLACES_HTTP_TIMEOUT_SECONDS,
        )  # fmt: skip
        parsed = pure.parse_maps_url(full)
    except pure.LinkError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from None
    except links.ResolveFailed as exc:
        raise HTTPException(422, {"code": "resolve_failed", "message": exc.message}) from None
    async with http_client(settings) as http:
        prov = providers_for(request, settings, http)
        try:
            pd = await prov.resolve(parsed)
        except ProviderError as exc:
            raise http_error(exc) from None
        pd.maps_url = body.url.strip()
        await svc.preview_photo_urls(prov, [pd], per_item=3)
    await svc.remember_previews(getattr(request.app.state, "redis", None), current.user.id, [pd])
    (dup,) = await svc.mark_duplicates(db, current.user.id, [pd])
    return s.PlaceResolveOut(preview=svc.preview_out(pd, dup), provider=pd.provider)


@router.post("/search", response_model=s.PlaceSearchOut, responses=LOOKUP_ERRORS)
async def search(
    body: s.PlaceSearchIn, request: Request, db: DbSession, current: CsrfProtected,
    settings: PlacesSettingsDep,
) -> s.PlaceSearchOut:  # fmt: skip
    """An explicit search (no type-ahead): previews, not saved. Google Text Search (biased
    to `near`), else Nominatim (bounded to `near` ± radius_km)."""
    await limit(request, current.user.id, settings.PLACES_RESOLVE_PER_MINUTE, 60,
                "places-lookup", "lookups a minute")  # fmt: skip
    near = (body.near.lat, body.near.lng) if body.near else None
    async with http_client(settings) as http:
        prov = providers_for(request, settings, http)
        try:
            found, provider = await prov.search(body.q, near, body.radius_km, body.limit)
            found = [await prov.with_photo(p) for p in found[:5]] + found[5:]
        except ProviderError as exc:
            raise http_error(exc) from None
        await svc.preview_photo_urls(prov, found[:5])
    await svc.remember_previews(getattr(request.app.state, "redis", None), current.user.id, found)
    dups = await svc.mark_duplicates(db, current.user.id, found)
    return s.PlaceSearchOut(
        items=[svc.preview_out(p, d) for p, d in zip(found, dups, strict=True)], provider=provider
    )


# --- export, delete-all, bulk, collections (before /{place_id}) ---------------------------------


@router.get("/export", responses={200: {"content": {"application/json": {}}}, 429: {}})
async def export(
    request: Request, db: DbSession, current: Current, settings: PlacesSettingsDep
) -> JSONResponse:
    """Every places row of yours (places, collections, visits, trips, stops, Trip Assistant
    runs and preferences) as a JSON download. PLACES_EXPORT_PER_HOUR; audited (counts only)."""
    await limit(request, current.user.id, settings.PLACES_EXPORT_PER_HOUR, 3600,
                "places-export", "exports an hour")  # fmt: skip
    data = await svc.export(db, current.user.id)
    counts = {k: len(v) for k, v in data["tables"].items()}
    audit.record(db, "places_exported", ClientInfo.from_request(request),
                 actor_user_id=current.user.id, details={"rows": counts})  # fmt: skip
    await db.commit()
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": f'attachment; filename="places-export-{stamp}.json"',
            "Cache-Control": "no-store",
        },
    )


@router.delete("/data", response_model=s.PlacesDeleteDataOut, responses={422: {}})
async def delete_data(
    body: s.PlacesDeleteDataIn, request: Request, db: DbSession, current: CsrfProtected
) -> s.PlacesDeleteDataOut:
    """Deletes every places row of yours. `confirm` must be exactly "delete all my places".
    Audited (counts only)."""
    if body.confirm != s.DELETE_PHRASE:
        raise HTTPException(
            422,
            {"code": "validation",
             "message": f'send {{"confirm": "{s.DELETE_PHRASE}"}} to delete everything'},
        )  # fmt: skip
    counts = await svc.delete_all(db, current.user.id)
    audit.record(db, "places_data_deleted", ClientInfo.from_request(request),
                 actor_user_id=current.user.id, details={"deleted": counts})  # fmt: skip
    await db.commit()
    return s.PlacesDeleteDataOut(deleted=counts)


@router.post("/bulk", response_model=s.PlaceBulkOut, responses=ERRORS)
async def bulk(body: s.PlaceBulkIn, db: DbSession, current: CsrfProtected) -> s.PlaceBulkOut:
    """One action on many of your places; ids that are not yours are ignored. `updated` is how
    many rows changed."""
    return s.PlaceBulkOut(updated=await run(svc.bulk(db, current.user.id, body)))


@router.get("/collections", response_model=Page[s.PlaceCollectionOut])
async def list_collections(
    db: DbSession,
    current: Current,
    limit_: Annotated[int, Query(alias="limit", ge=1, le=500)] = 500,
    offset: Offset = 0,
) -> Page[s.PlaceCollectionOut]:
    """Your collections by position."""
    items = await svc.list_collections(db, current.user.id)
    return Page(
        items=items[offset : offset + limit_], total=len(items), limit=limit_, offset=offset
    )


@router.post("/collections", response_model=s.PlaceCollectionOut, status_code=201, responses=ERRORS)
async def create_collection(
    body: s.PlaceCollectionIn, db: DbSession, current: CsrfProtected
) -> s.PlaceCollectionOut:
    return await run(svc.create_collection(db, current.user.id, body))


@router.patch("/collections/{collection_id}", response_model=s.PlaceCollectionOut, responses=ERRORS)
async def patch_collection(
    collection_id: uuid.UUID, body: s.PlaceCollectionPatch, db: DbSession, current: CsrfProtected
) -> s.PlaceCollectionOut:
    return await run(svc.patch_collection(db, current.user.id, collection_id, body))


@router.delete("/collections/{collection_id}", status_code=204, responses=ERRORS)
async def delete_collection(
    collection_id: uuid.UUID, db: DbSession, current: CsrfProtected
) -> None:
    """The collection goes; its places stay."""
    await run(svc.delete_collection(db, current.user.id, collection_id))


# --- places --------------------------------------------------------------------------------------


@router.get("", response_model=Page[s.PlaceOut], responses={422: {}})
async def list_places(
    db: DbSession, current: Current, archived: bool | None = None,
    collection_id: uuid.UUID | None = None, favorite: bool | None = None,
    visited: bool | None = None, q: Annotated[str | None, Query(max_length=200)] = None,
    sort: s.PlaceSort = "recent", limit_: Annotated[int, Query(alias="limit", ge=1, le=500)] = 100,
    offset: Offset = 0,
) -> Page[s.PlaceOut]:  # fmt: skip
    """Your places. `sort`: recent (pinned first), name, rating, visited (last visit)."""
    return await svc.list_places(
        db, current.user.id, archived=archived, collection_id=collection_id, favorite=favorite,
        visited=visited, q=q.strip() if q else None, sort=sort, limit=limit_, offset=offset,
    )  # fmt: skip


@router.post("", response_model=s.PlaceOut, status_code=201, responses=ERRORS)
async def create_place(
    body: s.PlaceCreateIn, request: Request, db: DbSession, current: CsrfProtected
) -> s.PlaceOut:
    """Saves a preview (from resolve / search; the server's own copy is used when it still has
    it) or a manual place. 409 duplicate_place with `place_id` when it is already saved (same
    provider place, or the same name within 75 m)."""
    redis = getattr(request.app.state, "redis", None)
    return await run(svc.create_place(db, redis, current.user.id, body))


@router.get("/{place_id}", response_model=s.PlaceOut, responses=ERRORS)
async def get_place(
    place_id: uuid.UUID,
    request: Request,
    db: DbSession,
    current: Current,
    settings: PlacesSettingsDep,
) -> s.PlaceOut:
    """A Google place older than PLACES_GOOGLE_REFRESH_DAYS is refreshed first when a key is
    set (best effort)."""
    async with http_client(settings) as http:
        prov = providers_for(request, settings, http)
        return await run(svc.get_place(db, current.user.id, place_id, prov, settings))


@router.patch("/{place_id}", response_model=s.PlaceOut, responses=ERRORS)
async def patch_place(
    place_id: uuid.UUID, body: s.PlacePatchIn, db: DbSession, current: CsrfProtected
) -> s.PlaceOut:
    """Needs the `version` you last read: 409 stale_version (`detail.current`) otherwise."""
    return await run(svc.patch_place(db, current.user.id, place_id, body))


@router.delete("/{place_id}", status_code=204, responses=ERRORS)
async def delete_place(place_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    """Also removes the place from your collections and trips (their stops)."""
    await run(svc.delete_place(db, current.user.id, place_id))


@router.post("/{place_id}/refresh", response_model=s.PlaceOut, responses={**ERRORS, 424: {}})
async def refresh_place(
    place_id: uuid.UUID, request: Request, db: DbSession, current: CsrfProtected,
    settings: PlacesSettingsDep,
) -> s.PlaceOut:  # fmt: skip
    """Re-reads the place from its provider (your name, notes and links are kept)."""
    async with http_client(settings) as http:
        prov = providers_for(request, settings, http)
        return await run(svc.refresh_place(db, current.user.id, place_id, prov))


@router.get("/{place_id}/photos/{key}", status_code=302, responses={302: {}, 404: {}, 424: {}})
async def photo(
    place_id: uuid.UUID, key: Annotated[str, Path(max_length=8)], request: Request,
    db: DbSession, current: Current, settings: PlacesSettingsDep,
    w: Annotated[int, Query(ge=16, le=4800)] = 800,
) -> Response:  # fmt: skip
    """302 to a fresh photo URL: Google's photoUri asked for now (never stored; cached an
    hour at most), or the Commons thumb. Google photo bytes never pass through Aureon."""
    p: Place = await run(svc._place(db, current.user.id, place_id))
    photo_meta = next((ph for ph in p.photos or [] if ph.get("key") == key), None)
    if photo_meta is None:
        raise HTTPException(404, {"code": "not_found", "message": "photo not found"})
    async with http_client(settings) as http:
        prov = providers_for(request, settings, http)
        try:
            url = await prov.photo_url(
                {"provider": p.provider, "provider_place_id": p.provider_place_id}, photo_meta, w
            )
        except ProviderError as exc:
            raise http_error(exc) from None
    if not url:
        raise HTTPException(
            424,
            {"code": "provider_unavailable", "message": "the photo is not available now",
             "provider": photo_meta.get("source")},
        )  # fmt: skip
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, max-age=600"})


@router.post("/{place_id}/visits", response_model=s.PlaceOut, status_code=201, responses=ERRORS)
async def add_visit(
    place_id: uuid.UUID, body: s.PlaceVisitIn, db: DbSession, current: CsrfProtected
) -> s.PlaceOut:
    """Records a visit on `visited_on` (one per day; a repeat is a no-op)."""
    return await run(svc.add_visit(db, current.user.id, place_id, body))


@router.delete("/{place_id}/visits", response_model=s.PlaceOut, responses=ERRORS)
async def delete_visit(
    place_id: uuid.UUID, visited_on: date, db: DbSession, current: CsrfProtected
) -> s.PlaceOut:
    return await run(svc.delete_visit(db, current.user.id, place_id, visited_on))


__all__ = ["router"]
