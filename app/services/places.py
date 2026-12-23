"""Places to Visit and trips (docs/50-places.md). Every query is scoped to the caller: another
account's row is "not found", exactly like a missing one (admins included).

Errors are PlacesError(status, code, message, extra) and leave the API as
{"detail": {"code", "message", ...extra}}. Creates carry a `client_id`: a replay returns the
row the first request stored (201) and writes nothing. Updates carry `version`: a mismatch is
409 stale_version with `detail.version` and `detail.current` (the server row).

Provider content: Google content other than the place id is kept at most
PLACES_GOOGLE_CACHE_DAYS (refreshed on read after PLACES_GOOGLE_REFRESH_DAYS when a key is
set; otherwise `cleanup` marks it stale and clears it). Photos are metadata only: never Google
photo bytes, photo resource names or photoUri.
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.places import (
    ALL_TABLES,
    Place,
    PlaceCollection,
    PlaceCollectionMember,
    PlacesAiPreferences,
    PlaceVisit,
    SuggestionRun,
    Trip,
    TripStop,
)
from app.places import pure
from app.places.providers import PlaceData, ProviderError, Providers
from app.places.settings import PlacesSettings
from app.schemas import places as s
from app.schemas.common import Page

log = get_logger("services.places")
PREVIEW_CACHE_S = 3600
STALE_RUN_MINUTES = 15
NOT_DELETED_GOOGLE_FIELDS = ("name", "provider_place_id", "notes")


@dataclass(slots=True)
class PlacesError(Exception):
    status: int
    code: str
    message: str
    extra: dict[str, Any] = field(default_factory=dict)

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def _now() -> datetime:
    return datetime.now(UTC)


def not_found(what: str) -> PlacesError:
    return PlacesError(404, "not_found", f"{what} not found")


def invalid(message: str) -> PlacesError:
    return PlacesError(422, "validation", message)


def _stale(current: int, row: Any) -> PlacesError:
    return PlacesError(
        409,
        "stale_version",
        "changed elsewhere: reload and try again",
        {"version": current, "current": row.model_dump(mode="json")},
    )


def _f(v: Decimal | float | None) -> float | None:
    return None if v is None else float(v)


def _clock(t: time | None) -> str | None:
    return t.strftime("%H:%M") if t is not None else None


def _parse_clock(v: str | None) -> time | None:
    return None if v is None else time.fromisoformat(v)


# --- output -----------------------------------------------------------------------------------


def photo_ref(p: dict[str, Any]) -> dict[str, Any]:
    """The public PhotoRef: internal fields (`file`, `ref`, `url`) stay inside."""
    return {
        "key": p.get("key"),
        "source": p.get("source"),
        "width": p.get("width"),
        "height": p.get("height"),
        "attribution": p.get("attribution") or {"text": ""},
    }


@dataclass(slots=True)
class Extras:
    visit_count: int = 0
    last_visited_on: date | None = None
    collection_ids: list[uuid.UUID] = field(default_factory=list)
    trip_ids: list[uuid.UUID] = field(default_factory=list)


async def _extras(
    db: AsyncSession, user_id: uuid.UUID, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, Extras]:
    out = {i: Extras() for i in ids}
    if not ids:
        return out
    for pid, n, last in await db.execute(
        select(PlaceVisit.place_id, func.count(), func.max(PlaceVisit.visited_on))
        .where(PlaceVisit.user_id == user_id, PlaceVisit.place_id.in_(ids))
        .group_by(PlaceVisit.place_id)
    ):
        out[pid].visit_count, out[pid].last_visited_on = int(n), last
    for pid, cid in await db.execute(
        select(PlaceCollectionMember.place_id, PlaceCollectionMember.collection_id)
        .where(PlaceCollectionMember.user_id == user_id, PlaceCollectionMember.place_id.in_(ids))
        .order_by(PlaceCollectionMember.added_at, PlaceCollectionMember.collection_id)
    ):
        out[pid].collection_ids.append(cid)
    for pid, tid in await db.execute(
        select(TripStop.place_id, TripStop.trip_id)
        .where(TripStop.user_id == user_id, TripStop.place_id.in_(ids))
        .distinct()
        .order_by(TripStop.trip_id)
    ):
        if tid not in out[pid].trip_ids:
            out[pid].trip_ids.append(tid)
    return out


def place_out(p: Place, x: Extras | None = None) -> s.PlaceOut:
    x = x or Extras()
    return s.PlaceOut(
        id=p.id, client_id=p.client_id, name=p.name, category=p.category,
        categories=list(p.categories or []), address=p.address, lat=p.lat, lng=p.lng,
        maps_url=p.maps_url, canonical_url=p.canonical_url, provider=p.provider,
        provider_place_id=p.provider_place_id,
        photos=[s.PhotoRef.model_validate(photo_ref(ph)) for ph in p.photos or []],
        rating=_f(p.rating), rating_count=p.rating_count,
        opening_hours=s.PlaceOpeningHours.model_validate(p.opening_hours)
        if p.opening_hours else None,
        website=p.website, phone=p.phone, attribution=p.attribution,
        refreshed_at=p.refreshed_at, provider_stale=p.provider_stale, notes=p.notes,
        favorite=p.favorite, pinned=p.pinned, archived=p.archived,
        visited=x.visit_count > 0, last_visited_on=x.last_visited_on, visit_count=x.visit_count,
        collection_ids=x.collection_ids, note_ids=list(p.note_ids or []), trip_ids=x.trip_ids,
        version=p.version, created_at=p.created_at, updated_at=p.updated_at,
    )  # fmt: skip


async def places_out(
    db: AsyncSession, user_id: uuid.UUID, rows: Sequence[Place]
) -> list[s.PlaceOut]:
    ex = await _extras(db, user_id, [p.id for p in rows])
    return [place_out(p, ex[p.id]) for p in rows]


async def one_place_out(db: AsyncSession, user_id: uuid.UUID, p: Place) -> s.PlaceOut:
    return (await places_out(db, user_id, [p]))[0]


def preview_out(
    pd: PlaceData, duplicate_of: uuid.UUID | None, maps_url: str | None = None
) -> s.PlacePreview:
    photos = [
        s.PhotoPreview.model_validate({**photo_ref(ph), "url": ph.get("url")}) for ph in pd.photos
    ]
    return s.PlacePreview(
        provider=pd.provider, provider_place_id=pd.provider_place_id, name=pd.name,
        category=pd.category, categories=pd.categories, address=pd.address, lat=pd.lat,
        lng=pd.lng, maps_url=maps_url or pd.maps_url, canonical_url=pd.canonical_url,
        photos=photos, rating=pd.rating, rating_count=pd.rating_count,
        opening_hours=s.PlaceOpeningHours.model_validate(pd.opening_hours)
        if pd.opening_hours else None,
        website=pd.website, phone=pd.phone, attribution=pd.attribution,
        duplicate_of=duplicate_of, confidence=pd.confidence,
    )  # fmt: skip


def collection_out(c: PlaceCollection, count: int) -> s.PlaceCollectionOut:
    return s.PlaceCollectionOut(
        id=c.id, client_id=c.client_id, name=c.name, icon=c.icon,
        cover_place_id=c.cover_place_id, position=c.position, place_count=count,
        version=c.version, created_at=c.created_at, updated_at=c.updated_at,
    )  # fmt: skip


def stop_out(x: TripStop) -> s.StopOut:
    return s.StopOut(
        id=x.id, client_id=x.client_id, trip_id=x.trip_id, place_id=x.place_id, day=x.day,
        position=x.position, time=_clock(x.time), duration_min=x.duration_min,
        status=x.status, note=x.note, calendar_doc_id=x.calendar_doc_id,
        reminder_doc_id=x.reminder_doc_id, version=x.version, created_at=x.created_at,
        updated_at=x.updated_at,
    )  # fmt: skip


def trip_out(t: Trip, stop_count: int, visited_count: int) -> s.TripOut:
    return s.TripOut(
        id=t.id, client_id=t.client_id, name=t.name, description=t.description, notes=t.notes,
        destinations=list(t.destinations or []), start_date=t.start_date, end_date=t.end_date,
        timezone=t.timezone, start_location=t.start_location, cover_place_id=t.cover_place_id,
        status=t.status, completed_at=t.completed_at, note_ids=list(t.note_ids or []),
        task_ids=list(t.task_ids or []), stop_count=stop_count, visited_count=visited_count,
        version=t.version, created_at=t.created_at, updated_at=t.updated_at,
    )  # fmt: skip


# --- generic helpers ---------------------------------------------------------------------------


async def _by_client(
    db: AsyncSession, model: Any, user_id: uuid.UUID, client_id: str | None
) -> Any:
    if client_id is None:
        return None
    return await db.scalar(
        select(model).where(model.user_id == user_id, model.client_id == client_id)
    )


async def _place(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, *, lock: bool = False
) -> Place:
    q = select(Place).where(Place.id == pid, Place.user_id == user_id)
    p = await db.scalar(q.with_for_update() if lock else q)
    if p is None:
        raise not_found("place")
    return p


async def _collection(
    db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID, *, lock: bool = False
) -> PlaceCollection:
    q = select(PlaceCollection).where(PlaceCollection.id == cid, PlaceCollection.user_id == user_id)
    c = await db.scalar(q.with_for_update() if lock else q)
    if c is None:
        raise not_found("collection")
    return c


async def trip_row(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, *, lock: bool = False
) -> Trip:
    q = select(Trip).where(Trip.id == tid, Trip.user_id == user_id)
    t = await db.scalar(q.with_for_update() if lock else q)
    if t is None:
        raise not_found("trip")
    return t


async def _own_places(db: AsyncSession, user_id: uuid.UUID, ids: Iterable[uuid.UUID]) -> None:
    wanted = set(ids)
    if not wanted:
        return
    n = await db.scalar(
        select(func.count())
        .select_from(Place)
        .where(Place.user_id == user_id, Place.id.in_(wanted))
    )
    if int(n or 0) != len(wanted):
        raise not_found("place")


async def _own_collections(db: AsyncSession, user_id: uuid.UUID, ids: Iterable[uuid.UUID]) -> None:
    wanted = set(ids)
    if not wanted:
        return
    n = await db.scalar(
        select(func.count())
        .select_from(PlaceCollection)
        .where(PlaceCollection.user_id == user_id, PlaceCollection.id.in_(wanted))
    )
    if int(n or 0) != len(wanted):
        raise not_found("collection")


def _bump(row: Any, now: datetime | None = None) -> None:
    row.version += 1
    row.updated_at = now or _now()


# --- providers info, previews ------------------------------------------------------------------


def providers_info(settings: PlacesSettings) -> s.PlaceProvidersOut:
    from app.places.providers import COMMONS_ATTRIBUTION, GOOGLE_ATTRIBUTION, OSM_ATTRIBUTION

    return s.PlaceProvidersOut(
        google=s.PlaceProvidersGoogle(
            configured=bool(settings.google_maps_key),
            routes_enabled=bool(settings.google_maps_key and settings.PLACES_ROUTES_ENABLED),
        ),
        osm=s.PlaceProvidersOsm(enabled=settings.PLACES_OSM_ENABLED),
        attribution={
            "google": GOOGLE_ATTRIBUTION,
            "osm": OSM_ATTRIBUTION,
            "commons": COMMONS_ATTRIBUTION,
        },
    )


def _preview_key(user_id: uuid.UUID, provider: str, pid: str) -> str:
    return f"places:preview:{user_id}:{provider}:{pid}"[:300]


async def remember_previews(
    redis: Any | None, user_id: uuid.UUID, items: Iterable[PlaceData]
) -> None:
    """The server's copy of what resolve/search answered, for an hour, so saving a preview
    stores provider data rather than what the client echoes back."""
    if redis is None:
        return
    import json

    try:
        for pd in items:
            if pd.provider_place_id:
                data = pd.to_json()
                data["photos"] = [{k: v for k, v in ph.items() if k != "url"} for ph in pd.photos]
                await redis.set(_preview_key(user_id, pd.provider, pd.provider_place_id),
                                json.dumps(data, default=str), ex=PREVIEW_CACHE_S)  # fmt: skip
    except Exception:  # Redis outage: the client's copy is used, sanitised
        log.warning("places_preview_cache_unavailable")


async def _remembered(
    redis: Any | None, user_id: uuid.UUID, provider: str, pid: str
) -> PlaceData | None:
    if redis is None:
        return None
    import json

    try:
        raw = await redis.get(_preview_key(user_id, provider, pid))
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return PlaceData.from_json(json.loads(raw))
    except (ValueError, TypeError):
        return None


def _client_preview(pv: s.PlacePreviewIn) -> PlaceData:
    """A client-sent preview, sanitised: Google photos keep only their index key and
    attribution (the server re-reads names on demand); Commons photos need the server's copy
    (their file name), so they are dropped here."""
    photos = []
    for i, ph in enumerate(pv.photos[:10]):
        if pv.provider == "google" and ph.get("source") == "google":
            raw_attr = ph.get("attribution")
            attr: dict[str, Any] = raw_attr if isinstance(raw_attr, dict) else {}
            photos.append(
                {
                    "key": f"g{i}",
                    "source": "google",
                    "width": ph.get("width") if isinstance(ph.get("width"), int) else None,
                    "height": ph.get("height") if isinstance(ph.get("height"), int) else None,
                    "attribution": {
                        k: (str(attr.get(k))[:300] if attr.get(k) is not None else None)
                        for k in ("text", "author", "author_url", "license", "license_url")
                    }
                    | {"text": str(attr.get("text") or "Google Maps")[:300]},
                }
            )
    return PlaceData(
        provider=pv.provider, provider_place_id=pv.provider_place_id, name=pv.name,
        category=pv.category, categories=list(pv.categories), address=pv.address, lat=pv.lat,
        lng=pv.lng if pv.lat is not None else None, maps_url=pv.maps_url,
        canonical_url=pv.canonical_url, photos=photos, rating=pv.rating,
        rating_count=pv.rating_count,
        opening_hours=pv.opening_hours.model_dump(mode="json") if pv.opening_hours else None,
        website=pv.website, phone=pv.phone,
        attribution="Google Maps" if pv.provider == "google" else "© OpenStreetMap contributors",
        confidence=pv.confidence or "nearby",
    )  # fmt: skip


async def server_preview(redis: Any | None, user_id: uuid.UUID, pv: s.PlacePreviewIn) -> PlaceData:
    found = await _remembered(redis, user_id, pv.provider, pv.provider_place_id)
    pd = found or _client_preview(pv)
    if pv.maps_url:
        pd.maps_url = pv.maps_url
    return pd


async def find_duplicate(
    db: AsyncSession, user_id: uuid.UUID, provider: str | None, pid: str | None, name: str,
    lat: float | None, lng: float | None, *, exclude: uuid.UUID | None = None,
) -> uuid.UUID | None:  # fmt: skip
    """The caller's saved place that is the same provider place, or has the same normalised
    name within 75 m."""
    if provider and pid and provider != "manual":
        q = select(Place.id).where(
            Place.user_id == user_id, Place.provider == provider, Place.provider_place_id == pid
        )
        if exclude is not None:
            q = q.where(Place.id != exclude)
        hit = await db.scalar(q)
        if hit is not None:
            return hit
    if lat is None or lng is None or not pure.normalise_name(name):
        return None
    d = 0.002  # ~220 m: a bounding box first, the exact check in Python
    q2 = select(Place.id, Place.name, Place.lat, Place.lng).where(
        Place.user_id == user_id,
        Place.lat.between(lat - d, lat + d),
        Place.lng.between(lng - d, lng + d),
    )
    if exclude is not None:
        q2 = q2.where(Place.id != exclude)
    rows = (await db.execute(q2.order_by(Place.created_at, Place.id))).all()
    me = pure.NamedPoint("new", name, lat, lng)
    dup = pure.find_duplicate(me, [pure.NamedPoint(str(i), n, la, ln) for i, n, la, ln in rows])
    return uuid.UUID(dup) if dup else None


async def mark_duplicates(
    db: AsyncSession, user_id: uuid.UUID, items: Sequence[PlaceData]
) -> list[uuid.UUID | None]:
    return [
        await find_duplicate(db, user_id, p.provider, p.provider_place_id, p.name, p.lat, p.lng)
        for p in items
    ]


async def preview_photo_urls(
    providers: Providers, items: Sequence[PlaceData], per_item: int = 1
) -> None:
    """A temporary `url` for the first `per_item` photos of each preview (Google: a photoUri
    fetched now and never stored; Commons: the thumb URL)."""
    for pd in items:
        for ph in pd.photos[:per_item]:
            if ph.get("url"):
                continue
            try:
                if ph.get("source") == "google" and providers.google and ph.get("ref"):
                    ph["url"] = await providers.google.photo_uri(str(ph["ref"]), 800)
                elif ph.get("source") == "commons" and providers.osm and ph.get("file"):
                    ph["url"] = await providers.osm.commons_thumb(str(ph["file"]), 800)
            except ProviderError:
                ph["url"] = None


# --- places --------------------------------------------------------------------------------------


def _stored_photos(pd: PlaceData) -> list[dict[str, Any]]:
    out = []
    for ph in pd.photos[:10]:
        keep = {k: ph.get(k) for k in ("key", "source", "width", "height", "attribution")}
        if ph.get("source") == "commons" and ph.get("file"):
            keep["file"] = str(ph["file"])[:240]
        out.append(keep)
    return out


def apply_provider(p: Place, pd: PlaceData, now: datetime, *, keep_name: bool = False) -> None:
    if not keep_name:
        p.name = pd.name
    p.category = pd.category if p.category == "other" or not keep_name else p.category
    p.categories = list(pd.categories)[:30]
    p.address = pd.address
    p.lat, p.lng = (pd.lat, pd.lng) if pd.lat is not None and pd.lng is not None else (None, None)
    p.canonical_url = pd.canonical_url
    p.photos = _stored_photos(pd)
    p.rating = Decimal(str(pd.rating)) if pd.rating is not None else None
    p.rating_count = pd.rating_count
    p.opening_hours = pd.opening_hours
    p.website = pd.website
    p.phone = pd.phone
    p.attribution = pd.attribution
    p.refreshed_at = now
    p.provider_stale = False


def new_place(user_id: uuid.UUID, client_id: str | None, pd: PlaceData) -> Place:
    now = _now()
    p = Place(
        user_id=user_id, client_id=client_id, name=pd.name, category=pd.category,
        provider=pd.provider, provider_place_id=pd.provider_place_id, maps_url=pd.maps_url,
        notes="", favorite=False, pinned=False, archived=False, note_ids=[], version=1,
        provider_stale=False,
    )  # fmt: skip
    apply_provider(p, pd, now)
    return p


def manual_place(user_id: uuid.UUID, client_id: str | None, m: s.PlaceManualIn) -> Place:
    return Place(
        user_id=user_id, client_id=client_id, name=m.name, category=m.category,
        categories=list(m.categories), address=m.address, lat=m.lat, lng=m.lng,
        maps_url=m.maps_url, canonical_url=pure.canonical_url(m.name, m.lat, m.lng, None),
        provider="manual", provider_place_id=None, photos=[], website=m.website, phone=m.phone,
        attribution=None, notes="", favorite=False, pinned=False, archived=False, note_ids=[],
        version=1, provider_stale=False,
    )  # fmt: skip


def _duplicate(pid: uuid.UUID) -> PlacesError:
    return PlacesError(
        409, "duplicate_place", "this place is already saved", {"place_id": str(pid)}
    )


async def list_places(
    db: AsyncSession, user_id: uuid.UUID, *, archived: bool | None, collection_id: uuid.UUID | None,
    favorite: bool | None, visited: bool | None, q: str | None, sort: str, limit: int, offset: int,
) -> Page[s.PlaceOut]:  # fmt: skip
    where: list[Any] = [Place.user_id == user_id]
    if archived is not None:
        where.append(Place.archived.is_(archived))
    if favorite is not None:
        where.append(Place.favorite.is_(favorite))
    if collection_id is not None:
        where.append(
            exists().where(
                PlaceCollectionMember.place_id == Place.id,
                PlaceCollectionMember.collection_id == collection_id,
                PlaceCollectionMember.user_id == user_id,
            )
        )
    has_visit = exists().where(PlaceVisit.place_id == Place.id, PlaceVisit.user_id == user_id)
    if visited is not None:
        where.append(has_visit if visited else ~has_visit)
    if q:
        like = f"%{q.replace('%', r'\%').replace('_', r'\_')}%"
        where.append(
            or_(Place.name.ilike(like), Place.address.ilike(like), Place.notes.ilike(like))
        )
    last_visit = (
        select(func.max(PlaceVisit.visited_on))
        .where(PlaceVisit.place_id == Place.id, PlaceVisit.user_id == user_id)
        .scalar_subquery()
    )
    orders: dict[str, list[Any]] = {
        "recent": [Place.pinned.desc(), Place.updated_at.desc()],
        "name": [func.lower(Place.name), Place.created_at],
        "rating": [Place.rating.desc().nulls_last(), func.lower(Place.name)],
        "visited": [last_visit.desc().nulls_last(), func.lower(Place.name)],
    }
    order = orders[sort]
    total = await db.scalar(select(func.count()).select_from(Place).where(*where))
    rows = (
        await db.scalars(
            select(Place).where(*where).order_by(*order, Place.id).limit(limit).offset(offset)
        )
    ).all()
    return Page(items=await places_out(db, user_id, rows), total=int(total or 0), limit=limit,
                offset=offset)  # fmt: skip


async def create_place(
    db: AsyncSession, redis: Any | None, user_id: uuid.UUID, body: s.PlaceCreateIn
) -> s.PlaceOut:
    old = await _by_client(db, Place, user_id, body.client_id)
    if old is not None:
        return await one_place_out(db, user_id, old)
    await _own_collections(db, user_id, body.collection_ids)
    if body.preview is not None:
        pd = await server_preview(redis, user_id, body.preview)
        p = new_place(user_id, body.client_id, pd)
    else:
        assert body.manual is not None
        p = manual_place(user_id, body.client_id, body.manual)
    dup = await find_duplicate(db, user_id, p.provider, p.provider_place_id, p.name, p.lat, p.lng)
    if dup is not None:
        raise _duplicate(dup)
    p.notes, p.favorite = body.notes, body.favorite
    db.add(p)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        again = await _by_client(db, Place, user_id, body.client_id)
        if again is not None:
            return await one_place_out(db, user_id, again)
        dup = await find_duplicate(
            db, user_id, p.provider, p.provider_place_id, p.name, p.lat, p.lng
        )
        raise _duplicate(dup) if dup else invalid("the place could not be saved") from None
    for cid in body.collection_ids:
        db.add(PlaceCollectionMember(collection_id=cid, place_id=p.id, user_id=user_id))
    await db.commit()
    await db.refresh(p)
    return await one_place_out(db, user_id, p)


async def get_place(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, providers: Providers | None = None,
    settings: PlacesSettings | None = None,
) -> s.PlaceOut:  # fmt: skip
    p = await _place(db, user_id, pid)
    if providers is not None and settings is not None:
        p = await maybe_refresh(db, user_id, p, providers, settings)
    return await one_place_out(db, user_id, p)


async def maybe_refresh(
    db: AsyncSession, user_id: uuid.UUID, p: Place, providers: Providers, settings: PlacesSettings
) -> Place:
    """A Google place whose content is older than PLACES_GOOGLE_REFRESH_DAYS is re-read when a
    key is set (best effort: a provider failure keeps the stored row)."""
    if p.provider != "google" or providers.google is None or not p.provider_place_id:
        return p
    limit = _now() - timedelta(days=settings.PLACES_GOOGLE_REFRESH_DAYS)
    if p.refreshed_at is not None and p.refreshed_at > limit and not p.provider_stale:
        return p
    pid = p.id
    try:
        await refresh_place(db, user_id, pid, providers)
    except (ProviderError, PlacesError) as exc:
        log.info("places_refresh_skipped", code=getattr(exc, "code", None))
        await db.rollback()
    return await _place(db, user_id, pid)


async def refresh_place(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, providers: Providers
) -> s.PlaceOut:
    p = await _place(db, user_id, pid)
    if p.provider == "manual" or not p.provider_place_id:
        raise invalid("a place added by hand has no provider to refresh from")
    pd = await providers.details(p.provider, p.provider_place_id)
    if pd is None:
        raise PlacesError(424, "provider_unavailable", "the provider no longer knows this place",
                          {"provider": p.provider})  # fmt: skip
    p = await _place(db, user_id, pid, lock=True)
    apply_provider(p, pd, _now(), keep_name=True)
    _bump(p)
    await db.commit()
    await db.refresh(p)
    return await one_place_out(db, user_id, p)


async def patch_place(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, body: s.PlacePatchIn
) -> s.PlaceOut:
    p = await _place(db, user_id, pid, lock=True)
    if p.version != body.version:
        raise _stale(p.version, await one_place_out(db, user_id, p))
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    for k, v in changes.items():
        if v is None:
            raise invalid(f"{k} cannot be null")
        setattr(p, k, v)
    _bump(p)
    await db.commit()
    await db.refresh(p)
    return await one_place_out(db, user_id, p)


async def _bump_trips_of_places(
    db: AsyncSession, user_id: uuid.UUID, place_ids: Sequence[uuid.UUID]
) -> None:
    """A deleted place takes its stops with it (FK cascade): those trips' order changed."""
    if not place_ids:
        return
    await db.execute(
        update(Trip)
        .where(
            Trip.user_id == user_id,
            Trip.id.in_(
                select(TripStop.trip_id).where(
                    TripStop.user_id == user_id, TripStop.place_id.in_(place_ids)
                )
            ),
        )
        .values(version=Trip.version + 1, updated_at=_now())
    )


async def delete_place(db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID) -> None:
    p = await _place(db, user_id, pid, lock=True)
    await _bump_trips_of_places(db, user_id, [p.id])
    await db.delete(p)
    await db.commit()


async def add_visit(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, body: s.PlaceVisitIn
) -> s.PlaceOut:
    p = await _place(db, user_id, pid)
    if body.trip_id is not None:
        await trip_row(db, user_id, body.trip_id)
    await db.execute(
        pg_insert(PlaceVisit)
        .values(user_id=user_id, place_id=p.id, visited_on=body.visited_on, trip_id=body.trip_id)
        .on_conflict_do_nothing(constraint="uq_place_visits_place_id_visited_on")
    )
    await db.commit()
    return await one_place_out(db, user_id, p)


async def delete_visit(
    db: AsyncSession, user_id: uuid.UUID, pid: uuid.UUID, visited_on: date
) -> s.PlaceOut:
    p = await _place(db, user_id, pid)
    await db.execute(
        delete(PlaceVisit).where(
            PlaceVisit.user_id == user_id, PlaceVisit.place_id == p.id,
            PlaceVisit.visited_on == visited_on,
        )
    )  # fmt: skip
    await db.commit()
    return await one_place_out(db, user_id, p)


async def bulk(db: AsyncSession, user_id: uuid.UUID, body: s.PlaceBulkIn) -> int:
    """Only the caller's places among `ids` are touched; the count says how many changed."""
    ids = list(
        await db.scalars(select(Place.id).where(Place.user_id == user_id, Place.id.in_(body.ids)))
    )
    if not ids:
        return 0
    now = _now()
    flags: dict[str, tuple[str, bool]] = {
        "archive": ("archived", True), "unarchive": ("archived", False),
        "favorite": ("favorite", True), "unfavorite": ("favorite", False),
        "pin": ("pinned", True), "unpin": ("pinned", False),
    }  # fmt: skip
    if body.action in flags:
        col, value = flags[body.action]
        res = await db.execute(
            update(Place)
            .where(Place.user_id == user_id, Place.id.in_(ids), getattr(Place, col).is_not(value))
            .values({col: value, "version": Place.version + 1, "updated_at": now})
        )
        n = int(res.rowcount or 0)  # type: ignore[attr-defined]
    elif body.action == "delete":
        await _bump_trips_of_places(db, user_id, ids)
        res = await db.execute(delete(Place).where(Place.user_id == user_id, Place.id.in_(ids)))
        n = int(res.rowcount or 0)  # type: ignore[attr-defined]
    else:
        assert body.collection_id is not None
        c = await _collection(db, user_id, body.collection_id, lock=True)
        if body.action == "add_to_collection":
            res = await db.execute(
                pg_insert(PlaceCollectionMember)
                .values([{"collection_id": c.id, "place_id": i, "user_id": user_id} for i in ids])
                .on_conflict_do_nothing()
            )
        else:
            res = await db.execute(
                delete(PlaceCollectionMember).where(
                    PlaceCollectionMember.user_id == user_id,
                    PlaceCollectionMember.collection_id == c.id,
                    PlaceCollectionMember.place_id.in_(ids),
                )
            )
        n = int(res.rowcount or 0)  # type: ignore[attr-defined]
        if n:
            _bump(c, now)
    await db.commit()
    return n


# --- collections ---------------------------------------------------------------------------------


async def _counts(
    db: AsyncSession, user_id: uuid.UUID, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = await db.execute(
        select(PlaceCollectionMember.collection_id, func.count())
        .where(
            PlaceCollectionMember.user_id == user_id, PlaceCollectionMember.collection_id.in_(ids)
        )
        .group_by(PlaceCollectionMember.collection_id)
    )
    return {cid: int(n) for cid, n in rows}


async def _collection_out(
    db: AsyncSession, user_id: uuid.UUID, c: PlaceCollection
) -> s.PlaceCollectionOut:
    return collection_out(c, (await _counts(db, user_id, [c.id])).get(c.id, 0))


async def list_collections(db: AsyncSession, user_id: uuid.UUID) -> list[s.PlaceCollectionOut]:
    rows = (
        await db.scalars(
            select(PlaceCollection)
            .where(PlaceCollection.user_id == user_id)
            .order_by(PlaceCollection.position, PlaceCollection.created_at, PlaceCollection.id)
        )
    ).all()
    counts = await _counts(db, user_id, [c.id for c in rows])
    return [collection_out(c, counts.get(c.id, 0)) for c in rows]


async def create_collection(
    db: AsyncSession, user_id: uuid.UUID, body: s.PlaceCollectionIn
) -> s.PlaceCollectionOut:
    old = await _by_client(db, PlaceCollection, user_id, body.client_id)
    if old is not None:
        return await _collection_out(db, user_id, old)
    if body.cover_place_id is not None:
        await _place(db, user_id, body.cover_place_id)
    position = body.position
    if position is None:
        top = await db.scalar(
            select(func.max(PlaceCollection.position)).where(PlaceCollection.user_id == user_id)
        )
        position = 0 if top is None else int(top) + 1
    c = PlaceCollection(
        user_id=user_id, client_id=body.client_id, name=body.name, icon=body.icon,
        cover_place_id=body.cover_place_id, position=position, version=1,
    )  # fmt: skip
    db.add(c)
    await db.commit()
    await db.refresh(c)
    return collection_out(c, 0)


async def patch_collection(
    db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID, body: s.PlaceCollectionPatch
) -> s.PlaceCollectionOut:
    c = await _collection(db, user_id, cid, lock=True)
    if c.version != body.version:
        raise _stale(c.version, await _collection_out(db, user_id, c))
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    for k in ("name", "position"):
        if k in changes and changes[k] is None:
            raise invalid(f"{k} cannot be null")
    if changes.get("cover_place_id") is not None:
        await _place(db, user_id, changes["cover_place_id"])
    for k, v in changes.items():
        setattr(c, k, v)
    _bump(c)
    await db.commit()
    await db.refresh(c)
    return await _collection_out(db, user_id, c)


async def delete_collection(db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID) -> None:
    c = await _collection(db, user_id, cid, lock=True)
    await db.delete(c)
    await db.commit()


# --- trips ---------------------------------------------------------------------------------------


async def _trip_counts(
    db: AsyncSession, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    if not ids:
        return {}
    rows = await db.execute(
        select(
            TripStop.trip_id,
            func.count(),
            func.count().filter(TripStop.status == "visited"),
        )
        .where(TripStop.trip_id.in_(ids))
        .group_by(TripStop.trip_id)
    )
    return {tid: (int(n), int(v)) for tid, n, v in rows}


async def _trip_out(db: AsyncSession, t: Trip) -> s.TripOut:
    n, v = (await _trip_counts(db, [t.id])).get(t.id, (0, 0))
    return trip_out(t, n, v)


async def list_trips(
    db: AsyncSession, user_id: uuid.UUID, status: str | None, limit: int, offset: int
) -> Page[s.TripOut]:
    where: list[Any] = [Trip.user_id == user_id]
    if status is not None:
        where.append(Trip.status == status)
    total = await db.scalar(select(func.count()).select_from(Trip).where(*where))
    rows = (
        await db.scalars(
            select(Trip)
            .where(*where)
            .order_by(Trip.start_date.desc().nulls_first(), Trip.created_at.desc(), Trip.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    counts = await _trip_counts(db, [t.id for t in rows])
    items = [trip_out(t, *counts.get(t.id, (0, 0))) for t in rows]
    return Page(items=items, total=int(total or 0), limit=limit, offset=offset)


def _location(v: Any) -> dict[str, Any] | None:
    if v is None:
        return None
    return (
        {"name": v.get("name", ""), "lat": v["lat"], "lng": v["lng"]}
        if isinstance(v, dict)
        else None
    )


async def create_trip(db: AsyncSession, user_id: uuid.UUID, body: s.TripIn) -> s.TripOut:
    old = await _by_client(db, Trip, user_id, body.client_id)
    if old is not None:
        return await _trip_out(db, old)
    if body.cover_place_id is not None:
        await _place(db, user_id, body.cover_place_id)
    status = body.status or "planned"
    t = Trip(
        user_id=user_id, client_id=body.client_id, name=body.name,
        description=body.description or "", notes=body.notes or "",
        destinations=list(body.destinations or []), start_date=body.start_date,
        end_date=body.end_date, timezone=body.timezone or "UTC",
        start_location=body.start_location.model_dump() if body.start_location else None,
        cover_place_id=body.cover_place_id, status=status,
        completed_at=_now() if status == "completed" else None,
        note_ids=list(body.note_ids or []), task_ids=list(body.task_ids or []), version=1,
    )  # fmt: skip
    db.add(t)
    await db.commit()
    await db.refresh(t)
    return trip_out(t, 0, 0)


async def stops_of(db: AsyncSession, trip_id: uuid.UUID) -> list[TripStop]:
    return list(
        (
            await db.scalars(
                select(TripStop)
                .where(TripStop.trip_id == trip_id)
                .order_by(
                    TripStop.day.asc().nulls_last(),
                    TripStop.position,
                    TripStop.created_at,
                    TripStop.id,
                )
            )
        ).all()
    )


def stop_infos(stops: Sequence[TripStop], places: dict[uuid.UUID, Place]) -> list[pure.StopInfo]:
    out = []
    for x in stops:
        p = places.get(x.place_id)
        out.append(
            pure.StopInfo(
                id=str(x.id),
                day=x.day,
                position=x.position,
                time=_clock(x.time),
                duration_min=x.duration_min,
                lat=p.lat if p else None,
                lng=p.lng if p else None,
                name=p.name if p else "",
                opening_hours=p.opening_hours if p else None,
                status=x.status,
            )
        )
    return out


async def trip_detail(db: AsyncSession, user_id: uuid.UUID, t: Trip) -> s.TripDetail:
    stops = await stops_of(db, t.id)
    place_ids = list(dict.fromkeys(x.place_id for x in stops))
    rows = (
        await db.scalars(select(Place).where(Place.user_id == user_id, Place.id.in_(place_ids)))
    ).all() if place_ids else []  # fmt: skip
    by_id = {p.id: p for p in rows}
    conflicts = pure.detect_conflicts(stop_infos(stops, by_id), t.start_date, t.end_date)
    visited = sum(1 for x in stops if x.status == "visited")
    base = trip_out(t, len(stops), visited)
    ordered = [by_id[i] for i in place_ids if i in by_id]
    return s.TripDetail(
        **base.model_dump(),
        stops=[stop_out(x) for x in stops],
        places=await places_out(db, user_id, ordered),
        conflicts=[s.TripConflict.model_validate(c) for c in conflicts],
    )


async def get_trip(db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID) -> s.TripDetail:
    return await trip_detail(db, user_id, await trip_row(db, user_id, tid))


async def patch_trip(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, body: s.TripPatch
) -> s.TripDetail:
    t = await trip_row(db, user_id, tid, lock=True)
    if t.version != body.version:
        raise _stale(t.version, await trip_detail(db, user_id, t))
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    for k in ("name", "description", "notes", "destinations", "timezone", "status", "note_ids",
              "task_ids"):  # fmt: skip
        if k in changes and changes[k] is None:
            raise invalid(f"{k} cannot be null")
    start = changes.get("start_date", t.start_date)
    end = changes.get("end_date", t.end_date)
    if start and end and end < start:
        raise invalid("end_date is before start_date")
    if changes.get("cover_place_id") is not None:
        await _place(db, user_id, changes["cover_place_id"])
    if "status" in changes and changes["status"] != t.status:
        t.completed_at = (
            _now()
            if changes["status"] == "completed"
            else (t.completed_at if changes["status"] == "archived" else None)
        )
    if "start_location" in changes:
        changes["start_location"] = _location(changes["start_location"])
    for k, v in changes.items():
        setattr(t, k, v)
    _bump(t)
    await db.commit()
    await db.refresh(t)
    return await trip_detail(db, user_id, t)


async def delete_trip(db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID) -> None:
    t = await trip_row(db, user_id, tid, lock=True)
    await db.delete(t)
    await db.commit()


async def duplicate_trip(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, body: s.TripDuplicateIn
) -> s.TripDetail:
    """A copy with every stop. With `start_date`, days shift by the same offset (and the end
    date with them); without it, the copy has no dates and every stop is unscheduled.
    Workspace links (calendar / reminder ids, note and task ids) are not copied."""
    old = await _by_client(db, Trip, user_id, body.client_id)
    if old is not None:
        return await trip_detail(db, user_id, old)
    src = await trip_row(db, user_id, tid)
    shift: timedelta | None = None
    start = end = None
    if body.start_date is not None:
        base = src.start_date or min(
            (x.day for x in await stops_of(db, src.id) if x.day), default=None
        )
        shift = (body.start_date - base) if base is not None else timedelta(0)
        start = body.start_date
        end = (src.end_date + shift) if src.end_date is not None else None
    t = Trip(
        user_id=user_id, client_id=body.client_id, name=body.name,
        description=src.description, notes=src.notes, destinations=list(src.destinations or []),
        start_date=start, end_date=end, timezone=src.timezone,
        start_location=src.start_location, cover_place_id=src.cover_place_id,
        status="planned", note_ids=[], task_ids=[], version=1,
    )  # fmt: skip
    db.add(t)
    await db.flush()
    unscheduled = 0
    for x in await stops_of(db, src.id):
        day = (x.day + shift) if (shift is not None and x.day is not None) else None
        if day is None:
            pos = unscheduled
            unscheduled += 1
        else:
            pos = x.position
        db.add(
            TripStop(
                user_id=user_id,
                trip_id=t.id,
                place_id=x.place_id,
                day=day,
                position=pos,
                time=x.time if day is not None else None,
                duration_min=x.duration_min,
                status="planned",
                note=x.note,
                version=1,
            )
        )
    await db.commit()
    await db.refresh(t)
    return await trip_detail(db, user_id, t)


async def _next_position(db: AsyncSession, trip_id: uuid.UUID, day: date | None) -> int:
    cond = TripStop.day.is_(None) if day is None else TripStop.day == day
    top = await db.scalar(
        select(func.max(TripStop.position)).where(TripStop.trip_id == trip_id, cond)
    )
    return 0 if top is None else int(top) + 1


async def save_or_reuse(
    db: AsyncSession, redis: Any | None, user_id: uuid.UUID, pd: PlaceData, client_id: str | None
) -> Place:
    """The saved place for a provider preview: an existing duplicate is reused (never a 409
    when adding to a trip), otherwise the preview is saved."""
    dup = await find_duplicate(
        db, user_id, pd.provider, pd.provider_place_id, pd.name, pd.lat, pd.lng
    )
    if dup is not None:
        return await _place(db, user_id, dup)
    p = new_place(user_id, client_id, pd)
    db.add(p)
    await db.flush()
    return p


async def add_stop(
    db: AsyncSession, redis: Any | None, user_id: uuid.UUID, tid: uuid.UUID, body: s.StopIn
) -> s.StopOut:
    old = await _by_client(db, TripStop, user_id, body.client_id)
    if old is not None:
        if old.trip_id != tid:
            raise PlacesError(409, "validation", "client_id was used for another trip")
        return stop_out(old)
    t = await trip_row(db, user_id, tid, lock=True)
    if body.place_id is not None:
        place = await _place(db, user_id, body.place_id)
    else:
        assert body.preview is not None
        pd = await server_preview(redis, user_id, body.preview)
        place = await save_or_reuse(db, redis, user_id, pd, f"{body.client_id}:place"[:64])
    x = TripStop(
        user_id=user_id, client_id=body.client_id, trip_id=t.id, place_id=place.id, day=body.day,
        position=await _next_position(db, t.id, body.day), time=_parse_clock(body.time),
        duration_min=body.duration_min, status="planned", note=body.note, version=1,
    )  # fmt: skip
    db.add(x)
    _bump(t)
    await db.commit()
    await db.refresh(x)
    return stop_out(x)


async def _stop(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, sid: uuid.UUID, *, lock: bool = False
) -> TripStop:
    q = select(TripStop).where(
        TripStop.id == sid, TripStop.trip_id == tid, TripStop.user_id == user_id
    )
    x = await db.scalar(q.with_for_update() if lock else q)
    if x is None:
        raise not_found("stop")
    return x


async def patch_stop(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, sid: uuid.UUID, body: s.StopPatch
) -> s.StopOut:
    t = await trip_row(db, user_id, tid, lock=True)
    x = await _stop(db, user_id, tid, sid, lock=True)
    if x.version != body.version:
        raise _stale(x.version, stop_out(x))
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    for k in ("status", "note"):
        if k in changes and changes[k] is None:
            raise invalid(f"{k} cannot be null")
    if "day" in changes and changes["day"] != x.day:
        x.day = changes.pop("day")
        x.position = await _next_position(db, t.id, x.day)
        if "time" not in changes:  # a time belongs to its day: moving clears it (never carried)
            x.time = None
        _bump(t)
    changes.pop("day", None)
    if "time" in changes:
        x.time = _parse_clock(changes.pop("time"))
    for k, v in changes.items():
        setattr(x, k, v)
    _bump(x)
    await db.commit()
    await db.refresh(x)
    return stop_out(x)


async def delete_stop(db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, sid: uuid.UUID) -> None:
    t = await trip_row(db, user_id, tid, lock=True)
    x = await _stop(db, user_id, tid, sid, lock=True)
    await db.delete(x)
    _bump(t)
    await db.commit()


async def put_schedule(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, body: s.TripScheduleIn
) -> s.TripDetail:
    """Bulk reorder / move. The trip's version guards the order; stops not listed keep their
    place. Every listed id must be a stop of this trip (404 otherwise)."""
    t = await trip_row(db, user_id, tid, lock=True)
    if t.version != body.version:
        raise _stale(t.version, await trip_detail(db, user_id, t))
    stops = {x.id: x for x in await stops_of(db, t.id)}
    if any(item.id not in stops for item in body.stops):
        raise not_found("stop")
    now = _now()
    for item in body.stops:
        x = stops[item.id]
        sent = item.model_dump(exclude_unset=True)
        changed = (x.day, x.position) != (item.day, item.position)
        if x.day != item.day and "time" not in sent:
            x.time = None  # moved to another day: its time is cleared, never carried over
        x.day, x.position = item.day, item.position
        if "time" in sent:
            x.time, changed = _parse_clock(item.time), changed or x.time != _parse_clock(item.time)
        if "duration_min" in sent:
            changed = changed or x.duration_min != item.duration_min
            x.duration_min = item.duration_min
        if "status" in sent and item.status is not None:
            changed = changed or x.status != item.status
            x.status = item.status
        if changed:
            _bump(x, now)
    _bump(t, now)
    await db.commit()
    await db.refresh(t)
    return await trip_detail(db, user_id, t)


async def route(
    db: AsyncSession, user_id: uuid.UUID, tid: uuid.UUID, day: date | None,
    providers: Providers | None, settings: PlacesSettings,
) -> s.TripRouteOut:  # fmt: skip
    """Legs between consecutive stops of each day (or of `day`), skipped stops and stops
    without coordinates left out; `order_suggestion` is the deterministic nearest-neighbour +
    2-opt order of those stops, from the trip's start location when set."""
    t = await trip_row(db, user_id, tid)
    stops = [x for x in await stops_of(db, t.id) if x.status != "skipped" and x.day is not None]
    if day is not None:
        stops = [x for x in stops if x.day == day]
    pids = {x.place_id for x in stops}
    places: dict[uuid.UUID, Place] = {}
    if pids:
        q = select(Place).where(Place.user_id == user_id, Place.id.in_(pids))
        places = {p.id: p for p in (await db.scalars(q)).all()}
    google = (
        providers.google
        if providers is not None and settings.PLACES_ROUTES_ENABLED and providers.google
        else None
    )
    legs: list[s.TripLeg] = []
    by_day: dict[date, list[TripStop]] = {}
    for x in stops:
        assert x.day is not None
        by_day.setdefault(x.day, []).append(x)
    for d, items in sorted(by_day.items()):
        items.sort(key=lambda x: (x.position, x.created_at, x.id))
        for a, b in itertools.pairwise(items):
            pa, pb = places.get(a.place_id), places.get(b.place_id)
            if (
                not pa
                or not pb
                or pa.lat is None
                or pa.lng is None
                or pb.lat is None
                or pb.lng is None
            ):
                continue
            est = pure.leg((pa.lat, pa.lng), (pb.lat, pb.lng))
            km, minutes, method = est["distance_km"], est["travel_min"], "haversine"
            if google is not None:
                got = await google.route((pa.lat, pa.lng), (pb.lat, pb.lng))
                if got is not None:
                    km, minutes, method = got[0], got[1], "google_routes"
            legs.append(s.TripLeg(from_stop=a.id, to_stop=b.id, day=d, distance_km=km,
                                  travel_min=minutes, estimate=True, method=method))  # fmt: skip
    start = None
    if t.start_location and isinstance(t.start_location, dict):
        start = (float(t.start_location["lat"]), float(t.start_location["lng"]))
    pts = [
        (str(x.id), places[x.place_id].lat if x.place_id in places else None,
         places[x.place_id].lng if x.place_id in places else None)
        for x in stops
    ]  # fmt: skip
    order = [uuid.UUID(i) for i in pure.order_points(pts, start)] if pts else []
    return s.TripRouteOut(legs=legs, order_suggestion=order)


# --- export, delete-all -------------------------------------------------------------------------


def _row(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in obj.__table__.columns:
        v = getattr(obj, col.key)
        if isinstance(v, Decimal):
            v = float(v)
        elif isinstance(v, uuid.UUID):
            v = str(v)
        elif isinstance(v, datetime | date | time):
            v = v.isoformat()
        out[col.key] = v
    return out


async def export(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    tables: dict[str, list[dict[str, Any]]] = {}
    for model in ALL_TABLES:
        owner = model.user_id  # type: ignore[attr-defined]
        rows = (await db.scalars(select(model).where(owner == user_id))).all()
        tables[model.__tablename__] = [_row(r) for r in rows]
    return {
        "format": "aureon-places-export",
        "version": 1,
        "exported_at": _now().isoformat(),
        "attribution": {"google": "Google Maps", "osm": "© OpenStreetMap contributors"},
        "tables": tables,
    }


async def delete_all(db: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    """Every places row of the caller. ai.usage rows have no user and stay (budget history);
    the Observatory's orch runs stay with the account until it is deleted."""
    counts: dict[str, int] = {}
    for model in ALL_TABLES:
        owner = model.user_id  # type: ignore[attr-defined]
        res = await db.execute(delete(model).where(owner == user_id))
        counts[model.__tablename__] = int(res.rowcount or 0)  # type: ignore[attr-defined]
    return counts


# --- AI preferences ------------------------------------------------------------------------------


async def ai_preferences(db: AsyncSession, user_id: uuid.UUID) -> PlacesAiPreferences:
    row = await db.get(PlacesAiPreferences, user_id)
    if row is None:
        return PlacesAiPreferences(user_id=user_id, consent=False, actions={}, model_tier="fast")
    return row


async def save_ai_preferences(
    db: AsyncSession, user_id: uuid.UUID, body: s.TripAiPreferencesIn
) -> PlacesAiPreferences:
    row = await db.scalar(
        select(PlacesAiPreferences).where(PlacesAiPreferences.user_id == user_id).with_for_update()
    )
    if row is None:
        row = PlacesAiPreferences(user_id=user_id, consent=False, actions={}, model_tier="fast")
        db.add(row)
    now = _now()
    if body.consent is not None:
        if body.consent and not row.consent:
            row.consented_at = now
        if not body.consent:
            row.consented_at = None
        row.consent = body.consent
    if body.actions is not None:
        row.actions = {**(row.actions or {}), **body.actions.model_dump(exclude_none=True)}
    if body.model is not None:
        row.model_tier = body.model
    row.updated_at = now
    await db.commit()
    await db.refresh(row)
    return row


# --- the cache cleanup (scheduler) ---------------------------------------------------------------


async def cleanup(
    maker: async_sessionmaker[AsyncSession], settings: PlacesSettings, now: datetime | None = None
) -> dict[str, int]:
    """Daily: Google content older than PLACES_GOOGLE_CACHE_DAYS that was not refreshed is
    cleared (coordinates, address, rating, hours, phone, website, photos, types) and the
    place is marked provider_stale; the place id, the person's name, notes and links stay.
    Suggestion runs (which hold provider previews) older than
    PLACES_SUGGESTION_RETENTION_DAYS are deleted. Runs stuck in `running` (a crashed API
    process) are failed, with their Observatory run."""
    from app.models.orch import OrchTask

    now = now or _now()
    cutoff = now - timedelta(days=settings.PLACES_GOOGLE_CACHE_DAYS)
    async with maker() as db, db.begin():
        stale = await db.execute(
            update(Place)
            .where(
                Place.provider == "google",
                Place.provider_stale.is_(False),
                or_(Place.refreshed_at.is_(None), Place.refreshed_at < cutoff),
            )
            .values(
                provider_stale=True,
                lat=None,
                lng=None,
                address=None,
                rating=None,
                rating_count=None,
                opening_hours=None,
                phone=None,
                website=None,
                photos=[],
                categories=[],
                version=Place.version + 1,
                updated_at=now,
            )
        )
        runs = await db.execute(
            delete(SuggestionRun).where(
                SuggestionRun.created_at
                < now - timedelta(days=settings.PLACES_SUGGESTION_RETENTION_DAYS)
            )
        )
        stuck_ids = list(
            await db.scalars(
                select(SuggestionRun.run_id).where(
                    SuggestionRun.status == "running",
                    SuggestionRun.created_at < now - timedelta(minutes=STALE_RUN_MINUTES),
                    SuggestionRun.run_id.is_not(None),
                )
            )
        )
        stuck = await db.execute(
            update(SuggestionRun)
            .where(
                SuggestionRun.status == "running",
                SuggestionRun.created_at < now - timedelta(minutes=STALE_RUN_MINUTES),
            )
            .values(status="failed", error="abandoned", finished_at=now)
        )
        if stuck_ids:
            await db.execute(
                update(OrchTask)
                .where(and_(OrchTask.id.in_(stuck_ids), OrchTask.status == "running"))
                .values(status="failed", finished_at=now, updated_at=now)
            )
    out = {
        "google_cleared": int(stale.rowcount or 0),  # type: ignore[attr-defined]
        "runs_deleted": int(runs.rowcount or 0),  # type: ignore[attr-defined]
        "runs_abandoned": int(stuck.rowcount or 0),  # type: ignore[attr-defined]
    }
    log.info("places_cleanup", **out)
    return out


__all__ = ["PlacesError"]
