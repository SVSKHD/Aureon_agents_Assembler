"""Place-data providers (docs/50-places.md, docs/places/providers.md).

- Google Places API (New), when GOOGLE_MAPS_API_KEY is set: Place Details, Text Search,
  Nearby Search and Place Photos, always with a minimal X-Goog-FieldMask (billing follows the
  most expensive field requested). Only the place id is kept indefinitely; everything else is
  cached by the caller for at most PLACES_GOOGLE_CACHE_DAYS. Photo resource names are kept
  only in memory for the request that needs them; a photo's `photoUri` is cached in Redis for
  at most an hour and never written to the database.
- OpenStreetMap, when PLACES_OSM_ENABLED: Nominatim (one request per second across the whole
  app through a Redis slot, an identifying User-Agent, responses cached 7 days, explicit
  searches only), Overpass (one query at a time, small radius, backoff on 429, cached a
  day) and Wikidata P18 → Wikimedia Commons for photos (author, licence, licence URL).

Fixed hosts only: nothing here builds a URL from user input except path segments that were
validated against strict patterns. Errors are ProviderError(status, code, message, extra).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote

import httpx

from app.core.logging import get_logger
from app.places import pure
from app.places.settings import PlacesSettings

log = get_logger("places.providers")

GOOGLE_PLACES = "https://places.googleapis.com/v1"
GOOGLE_ROUTES = "https://routes.googleapis.com/directions/v2:computeRoutes"
NOMINATIM = "https://nominatim.openstreetmap.org"
OVERPASS = "https://overpass-api.de/api/interpreter"
WIKIDATA = "https://www.wikidata.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"

GOOGLE_ATTRIBUTION = "Google Maps"
OSM_ATTRIBUTION = "© OpenStreetMap contributors"
COMMONS_ATTRIBUTION = "Wikimedia Commons"

MAX_RESPONSE_BYTES = 2_000_000
MAX_PHOTOS = 10
NOMINATIM_CACHE_S = 7 * 24 * 3600
OVERPASS_CACHE_S = 24 * 3600
COMMONS_CACHE_S = 7 * 24 * 3600
GOOGLE_PHOTO_URI_CACHE_S = 3600  # Google terms: photoUri is short-lived; never stored in the DB
NOMINATIM_SLOT_MS = 1000
NOMINATIM_MAX_WAIT_S = 8.0
OVERPASS_BACKOFF_S = 120
OVERPASS_MAX_RADIUS_M = 10_000
GOOGLE_NEARBY_MAX_RADIUS_M = 50_000

# X-Goog-FieldMask per call (docs/places/providers.md has the SKU each one bills).
DETAILS_FIELDS = (
    "id,displayName,formattedAddress,location,types,primaryType,rating,userRatingCount,"
    "regularOpeningHours,websiteUri,internationalPhoneNumber,photos,businessStatus"
)
PHOTO_FIELDS = "id,photos"
SEARCH_FIELDS = (
    "places.id,places.displayName,places.formattedAddress,places.location,places.types,"
    "places.primaryType,places.rating,places.userRatingCount,places.photos,places.businessStatus"
)
NEARBY_FIELDS = SEARCH_FIELDS + ",places.regularOpeningHours"
ID_FIELDS = "places.id"

_GOOGLE_ID = re.compile(r"^[A-Za-z0-9_-]{10,300}$")
_GOOGLE_PHOTO = re.compile(r"^places/[A-Za-z0-9_-]{10,300}/photos/[A-Za-z0-9_-]{10,1000}$")
_OSM_ID = re.compile(r"^[NWR]\d{1,15}$")
_QID = re.compile(r"^Q\d{1,12}$")
_TAGS = re.compile(r"<[^>]+>")

# Candidate groups for the Trip Assistant: Google place types, and OSM tag filters for
# Overpass (key, regex or None for "any value").
GOOGLE_TYPES: dict[str, list[str]] = {
    "general": ["tourist_attraction", "museum", "historical_landmark", "park", "art_gallery"],
    "temples": ["hindu_temple", "buddhist_temple", "church", "mosque", "place_of_worship"],
    "food": ["restaurant", "cafe"],
    "family": ["amusement_park", "zoo", "aquarium", "park", "museum"],
}
OSM_FILTERS: dict[str, list[tuple[str, str | None]]] = {
    "general": [
        ("tourism", "^(attraction|museum|viewpoint|gallery)$"),
        ("historic", None),
        ("leisure", "^(park|garden)$"),
    ],
    "temples": [("amenity", "^place_of_worship$")],
    "food": [("amenity", "^(restaurant|cafe)$")],
    "family": [
        ("tourism", "^(zoo|theme_park|aquarium|museum)$"),
        ("leisure", "^(park|playground|water_park)$"),
    ],
}


class ProviderError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def unavailable(provider: str, message: str) -> ProviderError:
    return ProviderError(424, "provider_unavailable", message, provider=provider)


@dataclass(slots=True)
class PlaceData:
    """One place from a provider. `photos` carry internal fields: `ref` (a Google photo resource
    name: never persisted; a Commons file name: persisted as `file`)."""

    provider: str
    provider_place_id: str | None
    name: str
    category: str = "other"
    categories: list[str] = field(default_factory=list)
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    maps_url: str | None = None
    canonical_url: str | None = None
    photos: list[dict[str, Any]] = field(default_factory=list)
    rating: float | None = None
    rating_count: int | None = None
    opening_hours: dict[str, Any] | None = None
    website: str | None = None
    phone: str | None = None
    attribution: str | None = None
    confidence: str = "exact"
    business_status: str | None = None
    wikidata: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> PlaceData:
        keys = set(cls.__slots__)
        return cls(**{k: v for k, v in data.items() if k in keys})


# --- shared plumbing -----------------------------------------------------------------------


def http_client(settings: PlacesSettings) -> httpx.AsyncClient:
    """Fixed provider hosts only; redirects are never followed."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.PLACES_HTTP_TIMEOUT_SECONDS), follow_redirects=False
    )


def user_agent(settings: PlacesSettings) -> str:
    ua = (settings.NOMINATIM_USER_AGENT or "AureonAgentsAssembler/1.0").strip()[:200]
    contact = (settings.NOMINATIM_CONTACT or "").strip()[:200]
    return f"{ua} {contact}".strip() if contact and contact not in ua else ua


async def _send(
    http: httpx.AsyncClient,
    provider: str,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    data: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """One request; the body is read up to MAX_RESPONSE_BYTES and parsed as JSON. Network
    failures are provider_unavailable (424)."""
    try:
        async with http.stream(
            method, url, headers=headers, params=params, json=json_body, data=data
        ) as resp:
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise unavailable(provider, f"{provider} answered too much data")
                chunks.append(chunk)
            status = resp.status_code
    except httpx.HTTPError as exc:
        log.warning("places_provider_unreachable", provider=provider, error=type(exc).__name__)
        raise unavailable(provider, f"{provider} could not be reached") from None
    body = b"".join(chunks)
    try:
        return status, json.loads(body) if body else None
    except ValueError:
        return status, None


class Cache:
    """JSON values in Redis; every failure is a miss (fail open)."""

    def __init__(self, redis: Any | None) -> None:
        self.redis = redis

    @staticmethod
    def key(prefix: str, *parts: Any) -> str:
        raw = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))
        return f"places:{prefix}:{hashlib.sha256(raw.encode()).hexdigest()[:40]}"

    async def get(self, key: str) -> Any | None:
        if self.redis is None:
            return None
        try:
            raw = await self.redis.get(key)
        except Exception:  # Redis outage
            return None
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    async def set(self, key: str, value: Any, ttl_s: int) -> None:
        if self.redis is None:
            return
        try:
            await self.redis.set(key, json.dumps(value, default=str), ex=ttl_s)
        except Exception:  # Redis outage: just no cache
            log.warning("places_cache_unavailable")


def _clip(text: Any, n: int) -> str | None:
    if not isinstance(text, str):
        return None
    t = " ".join(text.split())
    return t[:n] or None


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v)


# --- Google Places API (New) ---------------------------------------------------------------


def _google_hours(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    periods = []
    for p in raw.get("periods") or []:
        o, c = p.get("open") or {}, p.get("close")

        def dt(x: Mapping[str, Any]) -> dict[str, Any] | None:
            d, h, m = x.get("day"), x.get("hour", 0), x.get("minute", 0)
            if not (isinstance(d, int) and isinstance(h, int) and isinstance(m, int)):
                return None
            if not (0 <= d <= 6 and 0 <= h <= 24 and 0 <= m <= 59):
                return None
            return {"day": d, "time": pure.clock_text(min(h * 60 + m, 1439))}

        op = dt(o)
        if op is None:
            continue
        periods.append({"open": op, "close": dt(c) if isinstance(c, Mapping) else None})
    text = [t[:200] for t in raw.get("weekdayDescriptions") or [] if isinstance(t, str)][:14]
    return {"weekday_text": text, "periods": periods[:50]}


def _google_photos(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, p in enumerate(raw or []):
        if not isinstance(p, Mapping) or i >= MAX_PHOTOS:
            break
        name = p.get("name")
        if not isinstance(name, str) or not _GOOGLE_PHOTO.match(name):
            continue
        authors = [a for a in p.get("authorAttributions") or [] if isinstance(a, Mapping)]
        author = _clip(authors[0].get("displayName"), 200) if authors else None
        author_url = _clip(authors[0].get("uri"), 1000) if authors else None
        out.append(
            {
                "key": f"g{i}",
                "source": "google",
                "width": p.get("widthPx") if isinstance(p.get("widthPx"), int) else None,
                "height": p.get("heightPx") if isinstance(p.get("heightPx"), int) else None,
                "attribution": {
                    "text": f"Photo: {author} · {GOOGLE_ATTRIBUTION}"
                    if author
                    else GOOGLE_ATTRIBUTION,
                    "author": author,
                    "author_url": author_url,
                    "license": None,
                    "license_url": None,
                },
                "ref": name,
            }
        )
    return out


def google_place(raw: Mapping[str, Any], confidence: str = "exact") -> PlaceData | None:
    pid = raw.get("id")
    if not isinstance(pid, str) or not _GOOGLE_ID.match(pid):
        return None
    name = _clip((raw.get("displayName") or {}).get("text"), 200) or "Unnamed place"
    loc = raw.get("location") or {}
    lat, lng = _num(loc.get("latitude")), _num(loc.get("longitude"))
    if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        lat = lng = None
    types = [t for t in raw.get("types") or [] if isinstance(t, str)][:20]
    primary = raw.get("primaryType") if isinstance(raw.get("primaryType"), str) else None
    rating = _num(raw.get("rating"))
    count = raw.get("userRatingCount")
    return PlaceData(
        provider="google",
        provider_place_id=pid,
        name=name,
        category=pure.google_category(primary, types),
        categories=types,
        address=_clip(raw.get("formattedAddress"), 500),
        lat=lat,
        lng=lng,
        canonical_url=pure.canonical_url(name, lat, lng, pid),
        photos=_google_photos(raw.get("photos")),
        rating=round(rating, 1) if rating is not None and 0 <= rating <= 5 else None,
        rating_count=count if isinstance(count, int) and count >= 0 else None,
        opening_hours=_google_hours(raw.get("regularOpeningHours")),
        website=_clip(raw.get("websiteUri"), 1000),
        phone=_clip(raw.get("internationalPhoneNumber"), 64),
        attribution=GOOGLE_ATTRIBUTION,
        confidence=confidence,
        business_status=_clip(raw.get("businessStatus"), 40),
    )


class Google:
    def __init__(self, settings: PlacesSettings, http: httpx.AsyncClient, cache: Cache) -> None:
        self.key = settings.google_maps_key
        self.http, self.cache, self.settings = http, cache, settings

    async def _call(
        self, method: str, url: str, fields: str, *, body: Any = None, params: Any = None
    ) -> Any:
        headers = {"X-Goog-Api-Key": self.key, "X-Goog-FieldMask": fields}
        status, data = await _send(
            self.http, "google", method, url, headers=headers, json_body=body, params=params
        )
        if status == 404:
            return None
        if status == 429:
            raise ProviderError(429, "rate_limited", "Google is rate-limiting this key",
                                provider="google")  # fmt: skip
        if status != 200:
            log.warning("places_google_error", status=status)  # never the body or the key
            raise unavailable("google", f"Google Places answered HTTP {status}")
        return data

    async def details(self, place_id: str, *, fields: str = DETAILS_FIELDS) -> PlaceData | None:
        if not _GOOGLE_ID.match(place_id):
            return None
        data = await self._call("GET", f"{GOOGLE_PLACES}/places/{place_id}", fields)
        return google_place(data) if isinstance(data, Mapping) else None

    @staticmethod
    def _bias(near: tuple[float, float] | None, radius_m: float) -> dict[str, Any] | None:
        if near is None:
            return None
        return {
            "circle": {
                "center": {"latitude": near[0], "longitude": near[1]},
                "radius": max(1.0, min(radius_m, 50_000.0)),
            }
        }

    async def search_ids(
        self, q: str, near: tuple[float, float] | None, radius_m: float = 500, limit: int = 3
    ) -> list[str]:
        """Text Search with the id-only field mask (the cheapest Text Search SKU)."""
        body: dict[str, Any] = {"textQuery": q[:200], "pageSize": max(1, min(limit, 20))}
        if (bias := self._bias(near, radius_m)) is not None:
            body["locationBias"] = bias
        data = await self._call("POST", f"{GOOGLE_PLACES}/places:searchText", ID_FIELDS,
                                body=body)  # fmt: skip
        out = []
        for p in (data or {}).get("places") or []:
            pid = p.get("id") if isinstance(p, Mapping) else None
            if isinstance(pid, str) and _GOOGLE_ID.match(pid):
                out.append(pid)
        return out

    async def search(
        self, q: str, near: tuple[float, float] | None, radius_m: float, limit: int
    ) -> list[PlaceData]:
        body: dict[str, Any] = {"textQuery": q[:200], "pageSize": max(1, min(limit, 20))}
        if (bias := self._bias(near, radius_m)) is not None:
            body["locationBias"] = bias
        data = await self._call("POST", f"{GOOGLE_PLACES}/places:searchText", SEARCH_FIELDS,
                                body=body)  # fmt: skip
        found = [google_place(p, "nearby") for p in (data or {}).get("places") or []]
        return [p for p in found if p is not None]

    async def nearby(
        self, center: tuple[float, float], radius_m: float, types: Sequence[str], limit: int,
        rank: str = "POPULARITY",
    ) -> list[PlaceData]:  # fmt: skip
        body = {
            "includedTypes": list(types)[:50],
            "maxResultCount": max(1, min(limit, 20)),
            "rankPreference": rank,
            "locationRestriction": {
                "circle": {
                    "center": {"latitude": center[0], "longitude": center[1]},
                    "radius": max(1.0, min(radius_m, GOOGLE_NEARBY_MAX_RADIUS_M)),
                }
            },
        }
        data = await self._call("POST", f"{GOOGLE_PLACES}/places:searchNearby", NEARBY_FIELDS,
                                body=body)  # fmt: skip
        found = [google_place(p, "nearby") for p in (data or {}).get("places") or []]
        return [p for p in found if p is not None]

    async def photo_uri(self, photo_name: str, width: int) -> str | None:
        """A fresh photoUri (skipHttpRedirect): cached in Redis at most an hour, never stored."""
        if not _GOOGLE_PHOTO.match(photo_name):
            return None
        width = max(16, min(width, 4800))
        ck = Cache.key("gphoto", photo_name, width)
        if (hit := await self.cache.get(ck)) is not None:
            return str(hit)
        status, data = await _send(
            self.http, "google", "GET", f"{GOOGLE_PLACES}/{photo_name}/media",
            headers={"X-Goog-Api-Key": self.key},
            params={"maxWidthPx": width, "skipHttpRedirect": "true"},
        )  # fmt: skip
        if status != 200 or not isinstance(data, Mapping):
            if status not in (200, 404):
                log.warning("places_google_photo_error", status=status)
            return None
        uri = data.get("photoUri")
        if not isinstance(uri, str) or not uri.startswith("https://"):
            return None
        await self.cache.set(ck, uri, GOOGLE_PHOTO_URI_CACHE_S)
        return uri

    async def route(
        self, a: tuple[float, float], b: tuple[float, float]
    ) -> tuple[float, int] | None:
        """Routes API computeRoutes (DRIVE): (km, minutes), or None. Not cached (Google content)."""

        def wp(p: tuple[float, float]) -> dict[str, Any]:
            return {"location": {"latLng": {"latitude": p[0], "longitude": p[1]}}}

        try:
            status, data = await _send(
                self.http, "google", "POST", GOOGLE_ROUTES,
                headers={"X-Goog-Api-Key": self.key,
                         "X-Goog-FieldMask": "routes.duration,routes.distanceMeters"},
                json_body={"origin": wp(a), "destination": wp(b), "travelMode": "DRIVE"},
            )  # fmt: skip
        except ProviderError:
            return None
        if status != 200 or not isinstance(data, Mapping) or not data.get("routes"):
            return None
        r = data["routes"][0]
        meters, dur = r.get("distanceMeters"), str(r.get("duration") or "")
        m = re.fullmatch(r"(\d+)s", dur)
        if not isinstance(meters, int) or m is None:
            return None
        return round(meters / 1000, 2), max(1, round(int(m.group(1)) / 60))


# --- OpenStreetMap: Nominatim, Overpass, Wikidata / Commons --------------------------------

_LOCAL_SLOT = asyncio.Lock()
_local_last = [0.0]


def osm_id(osm_type: Any, oid: Any) -> str | None:
    t = str(osm_type or "").lower()
    letter = {"node": "N", "way": "W", "relation": "R", "n": "N", "w": "W", "r": "R"}.get(t)
    if letter is None or not isinstance(oid, int | str) or not str(oid).isdigit():
        return None
    return f"{letter}{oid}"


def nominatim_place(raw: Mapping[str, Any], confidence: str) -> PlaceData | None:
    pid = osm_id(raw.get("osm_type"), raw.get("osm_id"))
    if pid is None:
        return None
    try:
        lat, lng = float(raw.get("lat")), float(raw.get("lon"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    extra = raw.get("extratags") or {}
    names = raw.get("namedetails") or {}
    name = _clip(raw.get("name") or names.get("name") or "", 200)
    if not name:
        name = _clip(str(raw.get("display_name") or "").split(",")[0], 200) or "Unnamed place"
    cls = raw.get("category") or raw.get("class")
    typ = raw.get("type")
    qid = extra.get("wikidata") if isinstance(extra.get("wikidata"), str) else None
    return PlaceData(
        provider="osm",
        provider_place_id=pid,
        name=name,
        category=pure.osm_category(cls, typ, {"religion": str(extra.get("religion") or "")}),
        categories=[f"{cls}={typ}"] if cls and typ else [],
        address=_clip(raw.get("display_name"), 500),
        lat=round(lat, 7),
        lng=round(lng, 7),
        canonical_url=pure.canonical_url(name, round(lat, 7), round(lng, 7), None),
        opening_hours=pure.osm_opening_hours(extra.get("opening_hours")),
        website=_clip(extra.get("website") or extra.get("contact:website"), 1000),
        phone=_clip(extra.get("phone") or extra.get("contact:phone"), 64),
        attribution=OSM_ATTRIBUTION,
        confidence=confidence,
        wikidata=qid if qid and _QID.match(qid) else None,
    )


def overpass_place(raw: Mapping[str, Any]) -> PlaceData | None:
    tags = raw.get("tags") or {}
    pid = osm_id(raw.get("type"), raw.get("id"))
    name = _clip(tags.get("name"), 200)
    if pid is None or not name:
        return None
    lat, lng = raw.get("lat"), raw.get("lon")
    if lat is None and isinstance(raw.get("center"), Mapping):
        lat, lng = raw["center"].get("lat"), raw["center"].get("lon")
    if _num(lat) is None or _num(lng) is None:
        return None
    cls = next((k for k in ("tourism", "historic", "amenity", "leisure", "natural") if k in tags),
               None)  # fmt: skip
    typ = tags.get(cls) if cls else None
    qid = tags.get("wikidata")
    la, ln = round(float(lat), 7), round(float(lng), 7)  # type: ignore[arg-type]
    return PlaceData(
        provider="osm",
        provider_place_id=pid,
        name=name,
        category=pure.osm_category(cls, typ, tags),
        categories=[f"{cls}={typ}"] if cls and typ else [],
        lat=la,
        lng=ln,
        canonical_url=pure.canonical_url(name, la, ln, None),
        opening_hours=pure.osm_opening_hours(tags.get("opening_hours")),
        website=_clip(tags.get("website"), 1000),
        phone=_clip(tags.get("phone"), 64),
        attribution=OSM_ATTRIBUTION,
        confidence="nearby",
        wikidata=qid if isinstance(qid, str) and _QID.match(qid) else None,
    )


class Osm:
    def __init__(self, settings: PlacesSettings, http: httpx.AsyncClient, cache: Cache) -> None:
        self.http, self.cache, self.settings = http, cache, settings
        self.ua = user_agent(settings)

    async def _slot(self) -> None:
        """Nominatim's usage policy: at most one request per second, for the whole app."""
        redis = self.cache.redis
        deadline = time.monotonic() + NOMINATIM_MAX_WAIT_S
        if redis is not None:
            while True:
                try:
                    if await redis.set("places:nominatim:slot", "1", px=NOMINATIM_SLOT_MS, nx=True):
                        return
                    ttl = await redis.pttl("places:nominatim:slot")
                except Exception:  # Redis down: fall back to this process's own pacing
                    break
                if time.monotonic() >= deadline:
                    raise ProviderError(
                        429, "rate_limited", "OpenStreetMap search is busy; try again shortly",
                        provider="osm",
                    )  # fmt: skip
                await asyncio.sleep(max(0.05, min((ttl if ttl and ttl > 0 else 100) / 1000, 1.0)))
        async with _LOCAL_SLOT:
            wait = _local_last[0] + NOMINATIM_SLOT_MS / 1000 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            _local_last[0] = time.monotonic()

    async def _nominatim(self, path: str, params: dict[str, Any]) -> Any:
        params = {**params, "format": "jsonv2"}
        ck = Cache.key("nominatim", path, params)
        if (hit := await self.cache.get(ck)) is not None:
            return hit
        await self._slot()
        status, data = await _send(self.http, "osm", "GET", f"{NOMINATIM}/{path}",
                                   headers={"User-Agent": self.ua}, params=params)  # fmt: skip
        if status == 429:
            raise ProviderError(429, "rate_limited", "OpenStreetMap is rate-limiting requests",
                                provider="osm")  # fmt: skip
        if status != 200:
            raise unavailable("osm", f"Nominatim answered HTTP {status}")
        await self.cache.set(ck, data, NOMINATIM_CACHE_S)
        return data

    async def reverse(self, lat: float, lng: float) -> PlaceData | None:
        data = await self._nominatim(
            "reverse",
            {"lat": f"{lat:.7f}", "lon": f"{lng:.7f}", "zoom": 18, "extratags": 1,
             "namedetails": 1},
        )  # fmt: skip
        if not isinstance(data, Mapping) or data.get("error"):
            return None
        return nominatim_place(data, "nearby")

    async def search(
        self, q: str, near: tuple[float, float] | None, radius_km: float | None, limit: int
    ) -> list[PlaceData]:
        params: dict[str, Any] = {"q": q[:200], "limit": max(1, min(limit, 20)),
                                  "extratags": 1, "namedetails": 1}  # fmt: skip
        if near is not None:
            r = max(0.005, min((radius_km or 5) / 111.0, 1.0))
            params["viewbox"] = (
                f"{near[1] - r:.6f},{near[0] + r:.6f},{near[1] + r:.6f},{near[0] - r:.6f}"
            )
            params["bounded"] = 1
        data = await self._nominatim("search", params)
        found = [nominatim_place(p, "nearby") for p in data or [] if isinstance(p, Mapping)]
        return [p for p in found if p is not None]

    async def lookup(self, pid: str) -> PlaceData | None:
        if not _OSM_ID.match(pid):
            return None
        data = await self._nominatim("lookup", {"osm_ids": pid, "extratags": 1, "namedetails": 1})
        for p in data or []:
            if isinstance(p, Mapping) and (found := nominatim_place(p, "exact")) is not None:
                return found
        return None

    async def overpass(
        self, center: tuple[float, float], radius_m: float, group: str, limit: int
    ) -> list[PlaceData]:
        radius = int(max(100, min(radius_m, OVERPASS_MAX_RADIUS_M)))
        lat, lng = round(center[0], 5), round(center[1], 5)
        parts = []
        for key, rx in OSM_FILTERS.get(group, OSM_FILTERS["general"]):
            flt = f'["{key}"~"{rx}"]' if rx else f'["{key}"]'
            parts.append(f'nwr(around:{radius},{lat},{lng}){flt}["name"];')
        query = f"[out:json][timeout:25];({''.join(parts)});out center tags {int(limit) * 3};"
        ck = Cache.key("overpass", query)
        if (hit := await self.cache.get(ck)) is not None:
            data = hit
        else:
            data = await self._overpass(query)
            await self.cache.set(ck, data, OVERPASS_CACHE_S)
        found = [overpass_place(e) for e in (data or {}).get("elements") or []
                 if isinstance(e, Mapping)]  # fmt: skip
        return [p for p in found if p is not None]

    async def _overpass(self, query: str) -> Any:
        redis = self.cache.redis
        token = None
        if redis is not None:
            try:
                if await redis.exists("places:overpass:backoff"):
                    raise unavailable("osm", "Overpass asked us to slow down; try again later")
                token = hashlib.sha256(query.encode()).hexdigest()[:16]
                if not await redis.set("places:overpass:lock", token, ex=40, nx=True):
                    raise unavailable("osm", "another nearby search is running; try again")
            except ProviderError:
                raise
            except Exception:  # Redis down: run without the lock
                token = None
        try:
            status, data = await _send(self.http, "osm", "POST", OVERPASS,
                                       headers={"User-Agent": self.ua},
                                       data={"data": query})  # fmt: skip
        finally:
            if redis is not None and token is not None:
                try:
                    if await redis.get("places:overpass:lock") in (token, token.encode()):
                        await redis.delete("places:overpass:lock")
                except Exception:
                    log.warning("places_overpass_unlock_failed")
        if status in (429, 504):
            if redis is not None:
                try:
                    await redis.set("places:overpass:backoff", "1", ex=OVERPASS_BACKOFF_S)
                except Exception:
                    log.warning("places_overpass_backoff_unrecorded")
            raise unavailable("osm", "Overpass is busy; try again in a few minutes")
        if status != 200:
            raise unavailable("osm", f"Overpass answered HTTP {status}")
        return data

    async def _commons_info(self, file: str, width: int) -> dict[str, Any] | None:
        ck = Cache.key("commons", file, width)
        if (hit := await self.cache.get(ck)) is not None:
            return dict(hit)
        status, data = await _send(
            self.http, "commons", "GET", COMMONS, headers={"User-Agent": self.ua},
            params={"action": "query", "titles": f"File:{file}", "prop": "imageinfo",
                    "iiprop": "url|size|extmetadata", "iiurlwidth": width, "format": "json"},
        )  # fmt: skip
        if status != 200 or not isinstance(data, Mapping):
            return None
        pages = ((data.get("query") or {}).get("pages") or {}).values()
        for page in pages:
            infos = page.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]
            meta = info.get("extmetadata") or {}

            def mv(k: str, meta: Mapping[str, Any] = meta) -> str | None:
                v = (meta.get(k) or {}).get("value")
                return _clip(html.unescape(_TAGS.sub("", v)), 300) if isinstance(v, str) else None

            out = {
                "thumb": info.get("thumburl") or info.get("url"),
                "width": info.get("thumbwidth") or info.get("width"),
                "height": info.get("thumbheight") or info.get("height"),
                "author": mv("Artist"),
                "license": mv("LicenseShortName"),
                "license_url": mv("LicenseUrl"),
            }
            await self.cache.set(ck, out, COMMONS_CACHE_S)
            return out
        return None

    async def commons_photo(self, qid: str) -> dict[str, Any] | None:
        """Wikidata P18 (image) → Commons metadata: one photo with author and licence."""
        if not _QID.match(qid):
            return None
        ck = Cache.key("wikidata_p18", qid)
        file = await self.cache.get(ck)
        if file is None:
            status, data = await _send(
                self.http, "wikidata", "GET", WIKIDATA, headers={"User-Agent": self.ua},
                params={"action": "wbgetclaims", "entity": qid, "property": "P18",
                        "format": "json"},
            )  # fmt: skip
            if status != 200 or not isinstance(data, Mapping):
                return None
            claims = (data.get("claims") or {}).get("P18") or []
            try:
                file = claims[0]["mainsnak"]["datavalue"]["value"]
            except (KeyError, IndexError, TypeError):
                file = ""
            await self.cache.set(ck, file, COMMONS_CACHE_S)
        if not isinstance(file, str) or not file or len(file) > 240:
            return None
        info = await self._commons_info(file, 800)
        if info is None:
            return None
        author = info.get("author")
        lic = info.get("license")
        text = " · ".join(x for x in (author, lic, COMMONS_ATTRIBUTION) if x)
        orig_w, orig_h = info.get("width"), info.get("height")
        return {
            "key": "c0",
            "source": "commons",
            "width": orig_w if isinstance(orig_w, int) else None,
            "height": orig_h if isinstance(orig_h, int) else None,
            "attribution": {
                "text": text,
                "author": author,
                "author_url": None,
                "license": lic,
                "license_url": info.get("license_url"),
            },
            "file": file,
            "ref": file,
            "url": info.get("thumb"),
        }

    async def commons_thumb(self, file: str, width: int) -> str | None:
        info = await self._commons_info(file, max(16, min(width, 3000)))
        thumb = info.get("thumb") if info else None
        return thumb if isinstance(thumb, str) and thumb.startswith("https://") else None


# --- the facade ----------------------------------------------------------------------------


class Providers:
    """What the services use. `google` is None without a key; `osm` is None when off."""

    def __init__(
        self, settings: PlacesSettings, http: httpx.AsyncClient, redis: Any | None
    ) -> None:
        self.settings = settings
        self.cache = Cache(redis)
        self.google = Google(settings, http, self.cache) if settings.google_maps_key else None
        self.osm = Osm(settings, http, self.cache) if settings.PLACES_OSM_ENABLED else None

    @property
    def name(self) -> str:
        return "google" if self.google else "osm" if self.osm else "none"

    def require(self) -> None:
        if self.google is None and self.osm is None:
            raise ProviderError(424, "provider_not_configured",
                                "no place provider is configured on this server",
                                provider="none")  # fmt: skip

    async def with_photo(self, p: PlaceData) -> PlaceData:
        """OSM places get one Commons photo when Wikidata has one (best effort)."""
        if p.provider != "osm" or not p.wikidata or self.osm is None or p.photos:
            return p
        try:
            photo = await self.osm.commons_photo(p.wikidata)
        except ProviderError:
            return p
        return replace(p, photos=[photo]) if photo else p

    async def resolve(self, parsed: pure.ParsedLink) -> PlaceData:
        """The place a parsed Maps link points at. Google first (place id → Details; else Text
        Search near the coordinates, ids only, then Details), then OSM (Nominatim near the
        coordinates and name). 424 with `detail.parsed` when neither answers."""
        errors: list[ProviderError] = []
        near = (
            (parsed.lat, parsed.lng) if parsed.lat is not None and parsed.lng is not None else None
        )
        if self.google is not None:
            try:
                found = await self._google_resolve(parsed, near)
                if found is not None:
                    return found
            except ProviderError as exc:
                errors.append(exc)
        if self.osm is not None:
            try:
                found = await self._osm_resolve(parsed, near)
                if found is not None:
                    return await self.with_photo(found)
            except ProviderError as exc:
                errors.append(exc)
        parsed_out = {"name": parsed.name, "lat": parsed.lat, "lng": parsed.lng,
                      "maps_url": parsed.url}  # fmt: skip
        if self.google is None and self.osm is None:
            raise ProviderError(424, "provider_not_configured",
                                "no place provider is configured; add the place by hand",
                                provider="none", parsed=parsed_out)  # fmt: skip
        if errors:
            raise ProviderError(424, "provider_unavailable", errors[-1].message,
                                provider=errors[-1].extra.get("provider", self.name),
                                parsed=parsed_out)  # fmt: skip
        raise ProviderError(424, "provider_unavailable", "the place was not found; add it by hand",
                            provider=self.name, parsed=parsed_out)  # fmt: skip

    async def _google_resolve(
        self, parsed: pure.ParsedLink, near: tuple[float, float] | None
    ) -> PlaceData | None:
        g = self.google
        assert g is not None
        if parsed.place_id:
            found = await g.details(parsed.place_id)
            if found is not None:
                return found
        if parsed.name:
            ids = await g.search_ids(parsed.name, near, 500, 1)
            if ids:
                found = await g.details(ids[0])
                if found is not None:
                    found.confidence = "exact" if parsed.cid or parsed.place_id else "nearby"
                    return found
        elif near is not None:
            hits = await g.nearby(near, 50, ["point_of_interest"], 1, "DISTANCE")
            if hits and hits[0].provider_place_id:
                return await g.details(hits[0].provider_place_id)
        return None

    async def _osm_resolve(
        self, parsed: pure.ParsedLink, near: tuple[float, float] | None
    ) -> PlaceData | None:
        o = self.osm
        assert o is not None
        if parsed.name:
            hits = await o.search(parsed.name, near, 1.0 if near else None, 3)
            if near is not None:
                hits.sort(key=lambda p: pure.haversine_km(near[0], near[1], p.lat or 0, p.lng or 0))
            if hits:
                return hits[0]
        if near is not None:
            return await o.reverse(*near)
        return None

    async def search(
        self, q: str, near: tuple[float, float] | None, radius_km: float, limit: int
    ) -> tuple[list[PlaceData], str]:
        self.require()
        if self.google is not None:
            try:
                return await self.google.search(q, near, radius_km * 1000, limit), "google"
            except ProviderError:
                if self.osm is None:
                    raise
        assert self.osm is not None
        found = await self.osm.search(q, near, radius_km if near else None, limit)
        return found, "osm"

    async def details(self, provider: str, pid: str) -> PlaceData | None:
        if provider == "google":
            if self.google is None:
                raise ProviderError(
                    424, "provider_not_configured", "GOOGLE_MAPS_API_KEY is not set",
                    provider="google",
                )  # fmt: skip
            return await self.google.details(pid)
        if provider == "osm":
            if self.osm is None:
                raise ProviderError(424, "provider_not_configured",
                                    "PLACES_OSM_ENABLED is off", provider="osm")  # fmt: skip
            found = await self.osm.lookup(pid)
            return await self.with_photo(found) if found else None
        raise ProviderError(422, "validation", "a manual place has no provider to refresh from")

    async def candidates(
        self, group: str, center: tuple[float, float], radius_km: float, limit: int,
        rank: str = "POPULARITY",
    ) -> tuple[list[PlaceData], str]:  # fmt: skip
        self.require()
        if self.google is not None:
            try:
                types = GOOGLE_TYPES.get(group, GOOGLE_TYPES["general"])
                return await self.google.nearby(center, radius_km * 1000, types, limit, rank), (
                    "google"
                )
            except ProviderError:
                if self.osm is None:
                    raise
        assert self.osm is not None
        return await self.osm.overpass(center, radius_km * 1000, group, limit), "osm"

    async def verify(
        self, name: str, center: tuple[float, float], radius_km: float
    ) -> PlaceData | None:
        """A name the model proposed, looked up near the trip; None when not found within
        `radius_km`."""
        found, _ = await self.search(name, center, radius_km, 3)
        for p in found:
            if p.lat is None or p.lng is None:
                continue
            if pure.haversine_km(center[0], center[1], p.lat, p.lng) <= radius_km:
                return p
        return None

    async def photo_url(
        self, place: Mapping[str, Any], photo: Mapping[str, Any], width: int
    ) -> str | None:
        """A fresh URL for one saved photo: Google re-reads the place's photo list (names
        expire, so they are never stored) and asks for a photoUri; Commons asks for a thumb."""
        if photo.get("source") == "commons" and self.osm is not None:
            file = photo.get("file")
            return await self.osm.commons_thumb(str(file), width) if file else None
        if photo.get("source") == "google" and self.google is not None:
            pid = place.get("provider_place_id")
            if place.get("provider") != "google" or not isinstance(pid, str):
                return None
            ck = Cache.key("gphotos", pid)
            names = await self.cache.get(ck)
            if names is None:
                data = await self.google._call(
                    "GET", f"{GOOGLE_PLACES}/places/{quote(pid, safe='')}", PHOTO_FIELDS
                ) if _GOOGLE_ID.match(pid) else None  # fmt: skip
                names = [p["ref"] for p in _google_photos((data or {}).get("photos"))]
                await self.cache.set(ck, names, GOOGLE_PHOTO_URI_CACHE_S)
            key = str(photo.get("key") or "")
            if not key.startswith("g") or not key[1:].isdigit():
                return None
            i = int(key[1:])
            if i >= len(names):
                return None
            return await self.google.photo_uri(names[i], width)
        return None


__all__ = ["PlaceData", "ProviderError", "Providers"]
