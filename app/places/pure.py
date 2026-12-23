"""Deterministic, pure Places logic (docs/50-places.md): no network, no database, no AI, no
clock. The API services call these directly; app/plugins/library/places.py registers the same
functions as built-in plugins so workflows and the Observatory can name them.

- Google Maps links: the host allow-list and the URL parser (`check_maps_url`,
  `parse_maps_url`). Nothing here fetches anything; short links are followed by
  app/places/links.py, which re-checks every hop with `check_maps_url`.
- Names: `normalise_name`, `is_duplicate` (same normalised name within 75 m) and
  `find_duplicate`.
- Geometry: `haversine_km`, `travel_estimate` (road factor + speed: an estimate, never a
  route), `centroid`, `order_points` (nearest neighbour + 2-opt, deterministic).
- Opening hours: `is_open` on Google-style periods (day 0 = Sunday).
- Trips: `detect_conflicts`, `filter_candidates`, `suggest_slots` (only inside the trip's
  dates and only into free time; otherwise None).
"""

from __future__ import annotations

import ipaddress
import itertools
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, ClassVar
from urllib.parse import parse_qs, unquote, unquote_plus, urlsplit

EARTH_RADIUS_KM = 6371.0088
DUPLICATE_RADIUS_M = 75.0
# Travel estimates: straight-line distance x ROAD_FACTOR, walked below WALK_MAX_KM (road
# distance), driven above it. An estimate (`estimate: true`, method "haversine"), never a route.
ROAD_FACTOR = 1.3
WALK_KMH = 4.5
DRIVE_KMH = 30.0
WALK_MAX_KM = 1.0
DAY_CAPACITY_MIN = 12 * 60
DAY_START_MIN = 9 * 60
DAY_END_MIN = 20 * 60
DEFAULT_VISIT_MIN = 60
MAX_URL_CHARS = 2048
MAX_NAME_CHARS = 200
MAX_SLOT_DAYS = 60
WEEK_MIN = 7 * 24 * 60

# --- Google Maps links ---------------------------------------------------------------------

SHORT_HOSTS = frozenset({"maps.app.goo.gl", "goo.gl"})
# Google's country domains we accept for full Maps links (parsed only: never fetched).
GOOGLE_SUFFIXES = (
    "com", "ad", "ae", "al", "am", "as", "at", "az", "ba", "be", "bf", "bg", "bi", "bj", "bs",
    "bt", "by", "ca", "cd", "cf", "cg", "ch", "ci", "cl", "cm", "cn", "cv", "cz", "de", "dj",
    "dk", "dm", "dz", "ee", "es", "fi", "fm", "fr", "ga", "ge", "gg", "gl", "gm", "gr", "gy",
    "hn", "hr", "ht", "hu", "ie", "im", "iq", "is", "it", "je", "jo", "kg", "ki", "kz", "la",
    "li", "lk", "lt", "lu", "lv", "md", "me", "mg", "mk", "ml", "mn", "ms", "mu", "mv", "mw",
    "ne", "nl", "no", "nr", "nu", "pl", "pn", "ps", "pt", "ro", "rs", "ru", "rw", "sc", "se",
    "sh", "si", "sk", "sm", "sn", "so", "sr", "st", "td", "tg", "tl", "tm", "tn", "to", "tt",
    "vg", "vu", "ws",
    "co.ao", "co.bw", "co.ck", "co.cr", "co.id", "co.il", "co.in", "co.jp", "co.ke", "co.kr",
    "co.ls", "co.ma", "co.mz", "co.nz", "co.th", "co.tz", "co.ug", "co.uk", "co.uz", "co.ve",
    "co.vi", "co.za", "co.zm", "co.zw",
    "com.af", "com.ag", "com.ar", "com.au", "com.bd", "com.bh", "com.bn", "com.bo", "com.br",
    "com.bz", "com.co", "com.cu", "com.cy", "com.do", "com.ec", "com.eg", "com.et", "com.fj",
    "com.gh", "com.gi", "com.gt", "com.hk", "com.jm", "com.kh", "com.kw", "com.lb", "com.ly",
    "com.mm", "com.mt", "com.mx", "com.my", "com.na", "com.ng", "com.ni", "com.np", "com.om",
    "com.pa", "com.pe", "com.pg", "com.ph", "com.pk", "com.pr", "com.py", "com.qa", "com.sa",
    "com.sb", "com.sg", "com.sl", "com.sv", "com.tj", "com.tr", "com.tw", "com.ua", "com.uy",
    "com.vc", "com.vn",
)  # fmt: skip
_GOOGLE_SUFFIX_SET = frozenset(GOOGLE_SUFFIXES)

_COORD = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")
_AT = re.compile(r"^@(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)(?:,|$)")
_D3 = re.compile(r"!3d(-?\d{1,2}(?:\.\d+)?)!4d(-?\d{1,3}(?:\.\d+)?)")
_FEATURE = re.compile(r"(0x[0-9a-fA-F]{1,16}):(0x[0-9a-fA-F]{1,16})")
_FEATURE_IN_DATA = re.compile(r"!1s(0x[0-9a-fA-F]{1,16}:0x[0-9a-fA-F]{1,16})")
_PLACE_ID_IN_DATA = re.compile(r"!19s(ChIJ[A-Za-z0-9_-]{10,200})")
_PLACE_ID = re.compile(r"^[A-Za-z0-9_-]{10,300}$")
_CID = re.compile(r"^\d{1,20}$")


class LinkError(ValueError):
    """A Maps link refused before any lookup: `invalid_url` (422), `url_not_allowed` (400) or
    `unsupported_url` (422)."""

    STATUS: ClassVar[dict[str, int]] = {
        "invalid_url": 422,
        "url_not_allowed": 400,
        "unsupported_url": 422,
    }

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = self.STATUS[code]


@dataclass(frozen=True, slots=True)
class CheckedUrl:
    url: str
    host: str
    kind: str  # "short" (fetched for its Location header only) | "maps" (parsed, never fetched)


@dataclass(slots=True)
class ParsedLink:
    url: str
    name: str | None = None
    lat: float | None = None
    lng: float | None = None
    place_id: str | None = None
    cid: str | None = None
    feature_id: str | None = None
    # "place_id" | "feature" | "name_coords" | "name" | "coords"
    precision: str = "coords"
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "name": self.name,
            "lat": self.lat,
            "lng": self.lng,
            "place_id": self.place_id,
            "cid": self.cid,
            "feature_id": self.feature_id,
            "precision": self.precision,
        }


def _google_host(host: str) -> str | None:
    """'maps' for maps.google.<cc>, 'web' for (www.)google.<cc>, else None."""
    for prefix, kind in (("maps.google.", "maps"), ("www.google.", "web"), ("google.", "web")):
        if host.startswith(prefix) and host[len(prefix) :] in _GOOGLE_SUFFIX_SET:
            return kind
    return None


def check_maps_url(raw: str) -> CheckedUrl:
    """The allow-list: https only, no userinfo, no port but 443, no IP literals, and one of
    maps.app.goo.gl, goo.gl/maps/..., maps.google.<cc>, (www.)google.<cc>/maps... A URL with no
    scheme gets https://. Raises LinkError."""
    if not isinstance(raw, str):
        raise LinkError("invalid_url", "send the link as text")
    url = raw.strip()
    if not url:
        raise LinkError("invalid_url", "the link is empty")
    if len(url) > MAX_URL_CHARS:
        raise LinkError("invalid_url", f"the link is longer than {MAX_URL_CHARS} characters")
    if any(ord(c) < 0x21 or c in "\\\x7f" for c in url):
        raise LinkError("invalid_url", "the link contains spaces or control characters")
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise LinkError("invalid_url", "the link could not be read") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise LinkError("invalid_url", "this is not a web link")
    if parts.scheme.lower() != "https":
        raise LinkError("url_not_allowed", "only https:// Google Maps links are accepted")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise LinkError("url_not_allowed", "links with a user name or password are refused")
    if port not in (None, 443):
        raise LinkError("url_not_allowed", "links with a port are refused")
    if not parts.hostname:
        raise LinkError("invalid_url", "the link has no host")
    host = parts.hostname.rstrip(".").lower()
    if parts.netloc.startswith("[") or ":" in host:
        raise LinkError("url_not_allowed", "IP-address links are refused")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise LinkError("url_not_allowed", "IP-address links are refused")
    if all(p.isdigit() or p.startswith("0x") for p in host.split(".") if p):
        raise LinkError("url_not_allowed", "IP-address links are refused")
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        raise LinkError("url_not_allowed", "this is not a Google Maps link") from None
    path = parts.path or "/"
    if host == "maps.app.goo.gl":
        if path.strip("/") == "":
            raise LinkError("invalid_url", "the short link has no code")
        return CheckedUrl(url, host, "short")
    if host == "goo.gl":
        if not path.startswith("/maps/") or path.strip("/") == "maps":
            raise LinkError("url_not_allowed", "only goo.gl/maps/... short links are accepted")
        return CheckedUrl(url, host, "short")
    kind = _google_host(host)
    if kind == "maps":
        return CheckedUrl(url, host, "maps")
    if kind == "web":
        if path == "/maps" or path.startswith("/maps/") or path.startswith("/maps?"):
            return CheckedUrl(url, host, "maps")
        raise LinkError("url_not_allowed", "only Google Maps links (/maps/...) are accepted")
    raise LinkError("url_not_allowed", "this is not a Google Maps link")


def _coords(lat_s: str, lng_s: str) -> tuple[float, float] | None:
    try:
        lat, lng = float(lat_s), float(lng_s)
    except ValueError:
        return None
    if -90 <= lat <= 90 and -180 <= lng <= 180 and math.isfinite(lat) and math.isfinite(lng):
        return round(lat, 7), round(lng, 7)
    return None


def _clean_name(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = " ".join(unquote_plus(raw).split())
    text = "".join(c for c in text if unicodedata.category(c)[0] != "C")
    return text[:MAX_NAME_CHARS] or None


def _first(q: Mapping[str, list[str]], key: str) -> str | None:
    vals = q.get(key)
    return vals[0] if vals else None


def parse_maps_url(raw: str) -> ParsedLink:
    """Parse a full Google Maps link (after short links are expanded). Raises LinkError.

    Understood: /maps/place/NAME/@lat,lng,zoom/data=...!3d<lat>!4d<lng>!1s0x..:0x..!19sChIJ..
    (!3d/!4d, the place's own coordinates, win over the @ viewport), /maps/@lat,lng,
    ?cid=, ?q= (a name or "lat,lng"), ?ll=, /maps/search/?api=1&query=..&query_place_id=..,
    ?ftid=. /maps/dir/ (directions) and other /maps/search/ links are `unsupported_url`."""
    checked = check_maps_url(raw)
    if checked.kind != "maps":
        raise LinkError("unsupported_url", "expand the short link first")
    parts = urlsplit(checked.url)
    q = parse_qs(parts.query, keep_blank_values=False)
    segments = [s for s in parts.path.split("/") if s]
    if segments and segments[0] == "maps":
        segments = segments[1:]
    out = ParsedLink(url=checked.url)
    if segments and segments[0] == "dir":
        raise LinkError("unsupported_url", "directions links are not supported; share the place")
    if segments and segments[0] == "search":
        if _first(q, "api") != "1" or not (_first(q, "query") or _first(q, "query_place_id")):
            raise LinkError("unsupported_url", "search links are not supported; share the place")
    if (
        segments
        and segments[0] == "place"
        and len(segments) > 1
        and not segments[1].startswith("@")
    ):
        out.name = _clean_name(segments[1])
    viewport: tuple[float, float] | None = None
    exact: tuple[float, float] | None = None
    for seg in segments:
        m = _AT.match(seg)
        if m and viewport is None:
            viewport = _coords(m.group(1), m.group(2))
        if seg.startswith("data="):
            data = unquote(seg)
            if (d := _D3.search(data)) is not None:
                exact = _coords(d.group(1), d.group(2))
            if (f := _FEATURE_IN_DATA.search(data)) is not None:
                out.feature_id = f.group(1).lower()
            if (p := _PLACE_ID_IN_DATA.search(data)) is not None:
                out.place_id = p.group(1)
    if (cid := _first(q, "cid")) is not None:
        if not _CID.match(cid):
            raise LinkError("unsupported_url", "the link's place id could not be read")
        out.cid = cid
    if (ftid := _first(q, "ftid")) is not None:
        f2 = _FEATURE.fullmatch(ftid.strip())
        if f2 is None:
            raise LinkError("unsupported_url", "the link's place id could not be read")
        out.feature_id = f"{f2.group(1)}:{f2.group(2)}".lower()
    if (pid := _first(q, "query_place_id")) is not None:
        if not _PLACE_ID.match(pid):
            raise LinkError("unsupported_url", "the link's place id could not be read")
        out.place_id = pid
    for key in ("q", "query"):
        val = _first(q, key)
        if val is None:
            continue
        c = _COORD.match(val)
        if c is not None:
            exact = exact or _coords(c.group(1), c.group(2))
        elif out.name is None:
            out.name = _clean_name(val.removeprefix("loc:"))
    if (ll := _first(q, "ll")) is not None and viewport is None:
        c = _COORD.match(ll)
        if c is not None:
            viewport = _coords(c.group(1), c.group(2))
    if out.feature_id and out.cid is None:
        out.cid = str(int(out.feature_id.split(":")[1], 16))
    point = exact or viewport
    if point is not None:
        out.lat, out.lng = point
        if exact is None:
            out.notes.append("coordinates are the map's viewport, not the place itself")
    if out.place_id:
        out.precision = "place_id"
    elif out.cid:
        out.precision = "feature"
    elif out.name and point is not None:
        out.precision = "name_coords"
    elif out.name:
        out.precision = "name"
    elif point is not None:
        out.precision = "coords"
    else:
        raise LinkError("unsupported_url", "no place could be read from this link")
    return out


def canonical_url(name: str | None, lat: float | None, lng: float | None,
                  place_id: str | None) -> str | None:  # fmt: skip
    """Google's documented universal link: maps/search/?api=1&query=..[&query_place_id=..]."""
    from urllib.parse import quote

    if name:
        query = name
    elif lat is not None and lng is not None:
        query = f"{lat},{lng}"
    else:
        return None
    url = f"https://www.google.com/maps/search/?api=1&query={quote(query, safe='')}"
    if place_id:
        url += f"&query_place_id={quote(place_id, safe='')}"
    return url


# --- names and duplicates ------------------------------------------------------------------


def normalise_name(name: str | None) -> str:
    """Casefolded, without diacritics and punctuation, single-spaced."""
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", name)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.casefold()
    text = "".join(c if c.isalnum() else " " for c in text)
    return " ".join(text.split())


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


@dataclass(frozen=True, slots=True)
class NamedPoint:
    id: str
    name: str | None
    lat: float | None
    lng: float | None
    provider: str | None = None
    provider_place_id: str | None = None


def is_duplicate(a: NamedPoint, b: NamedPoint, radius_m: float = DUPLICATE_RADIUS_M) -> bool:
    """The same provider place, or the same normalised name within `radius_m` metres."""
    if (
        a.provider_place_id
        and b.provider_place_id
        and a.provider == b.provider
        and a.provider_place_id == b.provider_place_id
    ):
        return True
    na, nb = normalise_name(a.name), normalise_name(b.name)
    if not na or na != nb:
        return False
    if a.lat is None or a.lng is None or b.lat is None or b.lng is None:
        return False
    return haversine_km(a.lat, a.lng, b.lat, b.lng) * 1000 <= radius_m


def find_duplicate(
    candidate: NamedPoint, existing: Iterable[NamedPoint], radius_m: float = DUPLICATE_RADIUS_M
) -> str | None:
    """The id of the first existing point `candidate` duplicates (in the given order)."""
    for e in existing:
        if is_duplicate(candidate, e, radius_m):
            return e.id
    return None


# --- travel and ordering -------------------------------------------------------------------


def travel_estimate(distance_km: float) -> tuple[float, int, str]:
    """(road km, minutes, mode) from a straight-line distance: an estimate, never a route."""
    road = distance_km * ROAD_FACTOR
    if road <= 0:
        return 0.0, 0, "none"
    if road <= WALK_MAX_KM:
        return round(road, 2), max(1, math.ceil(road / WALK_KMH * 60)), "walk"
    return round(road, 2), max(1, math.ceil(road / DRIVE_KMH * 60)), "drive"


def leg(a: tuple[float, float], b: tuple[float, float]) -> dict[str, Any]:
    road, minutes, mode = travel_estimate(haversine_km(a[0], a[1], b[0], b[1]))
    return {
        "distance_km": road,
        "travel_min": minutes,
        "mode": mode,
        "estimate": True,
        "method": "haversine",
    }


def centroid(points: Iterable[tuple[float, float]]) -> tuple[float, float] | None:
    pts = list(points)
    if not pts:
        return None
    return (
        round(sum(p[0] for p in pts) / len(pts), 6),
        round(sum(p[1] for p in pts) / len(pts), 6),
    )


def _path_len(order: Sequence[int], dist: Sequence[Sequence[float]], start: int | None) -> float:
    total = 0.0
    prev = start
    for i in order:
        if prev is not None:
            total += dist[prev][i]
        prev = i
    return total


def order_points(
    points: Sequence[tuple[str, float | None, float | None]],
    start: tuple[float, float] | None = None,
) -> list[str]:
    """Visit order of (id, lat, lng) points: nearest neighbour from `start` (else from the
    first point), improved by 2-opt on the open path. Points without coordinates keep their
    order at the end. Deterministic: ties go to the lower input index."""
    located = [(pid, la, ln) for pid, la, ln in points if la is not None and ln is not None]
    missing = [pid for pid, la, ln in points if la is None or ln is None]
    n = len(located)
    if n <= 1:
        return [p[0] for p in located] + missing
    coords: list[tuple[float, float]] = [(float(p[1]), float(p[2])) for p in located]
    if start is not None:
        coords.append(start)
    m = len(coords)
    dist = [[haversine_km(*coords[i], *coords[j]) for j in range(m)] for i in range(m)]
    origin = n if start is not None else None
    remaining = list(range(n))
    order: list[int] = []
    cur = origin
    if cur is None:
        cur = remaining.pop(0)
        order.append(cur)
    while remaining:
        best = min(remaining, key=lambda j: (dist[cur][j], j))  # type: ignore[index]
        remaining.remove(best)
        order.append(best)
        cur = best
    improved = True
    rounds = 0
    while improved and rounds < 100:
        improved = False
        rounds += 1
        for i in range(0 if origin is not None else 1, n - 1):
            for k in range(i + 1, n):
                candidate = order[:i] + order[i : k + 1][::-1] + order[k + 1 :]
                if _path_len(candidate, dist, origin) + 1e-9 < _path_len(order, dist, origin):
                    order = candidate
                    improved = True
    return [located[i][0] for i in order] + missing


# --- opening hours -------------------------------------------------------------------------


def google_day(d: date) -> int:
    """0 = Sunday ... 6 = Saturday (Google's convention), from a date."""
    return (d.weekday() + 1) % 7


def clock_minutes(value: str | None) -> int | None:
    if value is None:
        return None
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value)
    if m is None:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def clock_text(minutes: int) -> str:
    minutes = max(0, min(minutes, 24 * 60 - 1))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _intervals(periods: Sequence[Mapping[str, Any]]) -> list[tuple[int, int]] | None:
    """Week-minute intervals [open, close); None = always open; [] = unknown/never."""
    out: list[tuple[int, int]] = []
    for p in periods:
        o = p.get("open") or {}
        c = p.get("close")
        od, ot = o.get("day"), clock_minutes(o.get("time"))
        if not isinstance(od, int) or ot is None or not 0 <= od <= 6:
            continue
        start = od * 1440 + ot
        if c is None:
            if ot == 0:
                return None  # Google's "open 24 hours": one period, no close
            continue
        cd, ct = c.get("day"), clock_minutes(c.get("time"))
        if not isinstance(cd, int) or ct is None or not 0 <= cd <= 6:
            continue
        end = cd * 1440 + ct
        if end <= start:
            end += WEEK_MIN
        out.append((start, end))
    return out


def is_open(
    hours: Mapping[str, Any] | None, day: date, start_min: int | None, duration_min: int = 0
) -> bool | None:
    """Whether the place is open for [start, start + duration) on `day`; with no start, whether
    it opens at all that day. None when the hours are unknown."""
    if not hours:
        return None
    periods = hours.get("periods") or []
    if not periods:
        return None
    iv = _intervals(periods)
    if iv is None:
        return True
    if not iv:
        return None
    gd = google_day(day)
    if start_min is None:
        lo, hi = gd * 1440, gd * 1440 + 1440
        return any(s + w < hi and e + w > lo for s, e in iv for w in (0, WEEK_MIN, -WEEK_MIN))
    s0 = gd * 1440 + start_min
    s1 = s0 + max(duration_min, 1)
    return any(s + w <= s0 and s1 <= e + w for s, e in iv for w in (0, WEEK_MIN, -WEEK_MIN))


def _free_windows(
    hours: Mapping[str, Any] | None, day: date, lo: int, hi: int
) -> list[tuple[int, int]]:
    """[lo, hi) narrowed to the place's opening intervals that day (whole range if unknown)."""
    if not hours or not (hours.get("periods") or []):
        return [(lo, hi)]
    iv = _intervals(hours.get("periods") or [])
    if iv is None:
        return [(lo, hi)]
    if not iv:
        return [(lo, hi)]
    base = google_day(day) * 1440
    out = []
    for s, e in iv:
        for w in (0, WEEK_MIN, -WEEK_MIN):
            a, b = max(lo, s + w - base), min(hi, e + w - base)
            if a < b:
                out.append((a, b))
    return sorted(out)


# --- trips: conflicts ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StopInfo:
    id: str
    day: date | None
    position: int
    time: str | None = None
    duration_min: int | None = None
    lat: float | None = None
    lng: float | None = None
    name: str = ""
    opening_hours: Mapping[str, Any] | None = None
    status: str = "planned"


def _by_day(stops: Iterable[StopInfo]) -> dict[date, list[StopInfo]]:
    days: dict[date, list[StopInfo]] = {}
    for s in stops:
        if s.day is not None and s.status != "skipped":
            days.setdefault(s.day, []).append(s)
    for v in days.values():
        v.sort(key=lambda s: (s.position, s.id))
    return dict(sorted(days.items()))


def detect_conflicts(
    stops: Sequence[StopInfo],
    start_date: date | None,
    end_date: date | None,
    *,
    day_capacity_min: int = DAY_CAPACITY_MIN,
) -> list[dict[str, Any]]:
    """Deterministic conflicts: outside_trip, overlap, tight_transfer, closed, overfull_day.
    Skipped stops are ignored. Every stop's timing is the person's own (no defaults)."""
    out: list[dict[str, Any]] = []

    def add(kind: str, ids: list[str], day: date | None, message: str) -> None:
        out.append({"kind": kind, "stop_ids": ids, "day": day, "message": message})

    for s in sorted(stops, key=lambda s: (s.day or date.max, s.position, s.id)):
        if s.day is None or s.status == "skipped":
            continue
        if (start_date and s.day < start_date) or (end_date and s.day > end_date):
            add("outside_trip", [s.id], s.day, f"{s.name or 'A stop'} is outside the trip's dates")
    for day, items in _by_day(stops).items():
        timed = [(s, clock_minutes(s.time)) for s in items]
        timed_only = [(s, t) for s, t in timed if t is not None]
        for i, (a, ta) in enumerate(timed_only):
            for b, tb in timed_only[i + 1 :]:
                assert ta is not None and tb is not None
                ea, eb = ta + (a.duration_min or 0), tb + (b.duration_min or 0)
                if ta == tb or (ta < eb and tb < ea):
                    add("overlap", [a.id, b.id], day,
                        f"{a.name or 'A stop'} and {b.name or 'another stop'} overlap")  # fmt: skip
        travel_total = 0
        for a, b in itertools.pairwise(items):
            if a.lat is None or a.lng is None or b.lat is None or b.lng is None:
                continue
            minutes = leg((a.lat, a.lng), (b.lat, b.lng))["travel_min"]
            travel_total += minutes
            ca, cb = clock_minutes(a.time), clock_minutes(b.time)
            if ca is None or cb is None or cb < ca:
                continue
            end_a = ca + (a.duration_min or 0)
            if end_a <= cb < end_a + minutes:
                add("tight_transfer", [a.id, b.id], day,
                    f"about {minutes} min from {a.name or 'a stop'} to {b.name or 'the next'}, "
                    f"but only {cb - end_a} min between them")  # fmt: skip
        for s in items:
            if s.opening_hours is None:
                continue
            ok = is_open(s.opening_hours, day, clock_minutes(s.time), s.duration_min or 0)
            if ok is False:
                when = f"at {s.time}" if s.time else "that day"
                add("closed", [s.id], day, f"{s.name or 'A stop'} is closed {when}")
        planned = sum(s.duration_min or 0 for s in items) + travel_total
        if planned > day_capacity_min:
            add("overfull_day", [s.id for s in items], day,
                f"{planned} min planned (visits and estimated travel), more than "
                f"{day_capacity_min} min")  # fmt: skip
    return out


# --- trips: candidates and slots -----------------------------------------------------------


def filter_candidates(
    candidates: Sequence[Mapping[str, Any]],
    exclude: Sequence[NamedPoint],
    center: tuple[float, float],
    radius_km: float,
    *,
    min_rating: float | None = None,
    max_rating_count: int | None = None,
    limit: int = 15,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Keep candidates within `radius_km` of `center` that are not already saved or in the
    trip (`exclude`), not permanently closed, and pass the rating filters; scored by rating
    (60 %) and closeness (40 %), ties by name then key. Returns (kept, dropped counts)."""
    dropped = {"duplicate": 0, "distance": 0, "closed": 0, "rating": 0, "no_location": 0}
    kept: list[dict[str, Any]] = []
    seen: list[NamedPoint] = list(exclude)
    for c in candidates:
        lat, lng = c.get("lat"), c.get("lng")
        if lat is None or lng is None:
            dropped["no_location"] += 1
            continue
        if c.get("business_status") in ("CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"):
            dropped["closed"] += 1
            continue
        d = haversine_km(center[0], center[1], float(lat), float(lng))
        if d > radius_km:
            dropped["distance"] += 1
            continue
        point = NamedPoint(
            str(c.get("key")), c.get("name"), float(lat), float(lng),
            c.get("provider"), c.get("provider_place_id"),
        )  # fmt: skip
        if find_duplicate(point, seen) is not None:
            dropped["duplicate"] += 1
            continue
        rating, count = c.get("rating"), c.get("rating_count")
        if min_rating is not None and (rating is None or float(rating) < min_rating):
            dropped["rating"] += 1
            continue
        if max_rating_count is not None and count is not None and int(count) > max_rating_count:
            dropped["rating"] += 1
            continue
        seen.append(point)
        score = 0.6 * (float(rating) / 5 if rating is not None else 0.5) + 0.4 * (
            1 - min(d / radius_km, 1.0) if radius_km > 0 else 1.0
        )
        kept.append({**c, "distance_km": round(d, 2), "score": round(score, 6)})
    kept.sort(key=lambda c: (-c["score"], normalise_name(c.get("name")), str(c.get("key"))))
    return kept[:limit], dropped


def _busy(stops: Sequence[StopInfo]) -> tuple[list[tuple[int, int]], int]:
    """Busy intervals of timed stops and the minutes untimed stops need that day."""
    busy: list[tuple[int, int]] = []
    loose = 0
    for s in stops:
        t = clock_minutes(s.time)
        d = s.duration_min if s.duration_min is not None else DEFAULT_VISIT_MIN
        if t is None:
            loose += d
        else:
            busy.append((t, t + d))
    return sorted(busy), loose


def suggest_slots(
    start_date: date | None,
    end_date: date | None,
    stops: Sequence[StopInfo],
    wants: Sequence[Mapping[str, Any] | None],
    *,
    duration_min: int = DEFAULT_VISIT_MIN,
    prefer_day: date | None = None,
    day_start: int = DAY_START_MIN,
    day_end: int = DAY_END_MIN,
) -> list[tuple[date | None, dict[str, str] | None]]:
    """One (day, {start, end}) per entry of `wants` (each the candidate's opening hours or
    None), assigned in order so two suggestions never share a window. Only days inside
    [start_date, end_date] (at most MAX_SLOT_DAYS), only free time between day_start and
    day_end, never over a timed stop, and only while the place is open when its hours are
    known; untimed stops use their duration (else DEFAULT_VISIT_MIN) of the day's capacity.
    (None, None) when the trip has no dates or nothing fits."""
    if start_date is None or end_date is None or end_date < start_date:
        return [(None, None) for _ in wants]
    days = [start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1)]
    days = days[:MAX_SLOT_DAYS]
    if prefer_day is not None:
        days = [d for d in days if d == prefer_day]
    by_day = _by_day(stops)
    state: dict[date, tuple[list[tuple[int, int]], int]] = {
        d: _busy(by_day.get(d, [])) for d in days
    }
    out: list[tuple[date | None, dict[str, str] | None]] = []
    for hours in wants:
        choice: tuple[int, date, int] | None = None
        for d in days:
            busy, loose = state[d]
            used = sum(e - s for s, e in busy) + loose
            free = (day_end - day_start) - used
            if free < duration_min:
                continue
            slot = _first_gap(busy, _free_windows(hours, d, day_start, day_end), duration_min)
            if slot is None:
                continue
            key = (-free, d, slot)
            if choice is None or key < (-choice[0], choice[1], choice[2]):
                choice = (free, d, slot)
        if choice is None:
            out.append((None, None))
            continue
        _, d, start = choice
        busy, loose = state[d]
        state[d] = (sorted([*busy, (start, start + duration_min)]), loose)
        out.append((d, {"start": clock_text(start), "end": clock_text(start + duration_min)}))
    return out


def _first_gap(
    busy: Sequence[tuple[int, int]], windows: Sequence[tuple[int, int]], need: int
) -> int | None:
    for lo, hi in windows:
        t = lo
        for s, e in busy:
            if e <= t:
                continue
            if s >= hi:
                break
            if s - t >= need:
                return t
            t = max(t, e)
        if hi - t >= need:
            return t
    return None


# --- provider data -> our vocabulary -------------------------------------------------------

# Google Places (New) types, first match wins (primaryType first, then `types` in order).
GOOGLE_CATEGORY: dict[str, str] = {
    "hindu_temple": "temple", "buddhist_temple": "temple", "temple": "temple",
    "place_of_worship": "religious", "church": "religious", "mosque": "religious",
    "synagogue": "religious", "shrine": "religious",
    "restaurant": "restaurant", "meal_takeaway": "restaurant", "food_court": "restaurant",
    "cafe": "cafe", "coffee_shop": "cafe", "bakery": "cafe", "tea_house": "cafe",
    "museum": "museum", "art_gallery": "museum",
    "park": "park", "national_park": "nature", "state_park": "nature", "garden": "park",
    "botanical_garden": "park", "playground": "park", "dog_park": "park",
    "beach": "beach",
    "observation_deck": "viewpoint", "scenic_spot": "viewpoint",
    "hiking_area": "nature", "natural_feature": "nature", "wildlife_park": "nature",
    "resort_hotel": "resort", "lodging": "hotel", "hotel": "hotel", "hostel": "hotel",
    "guest_house": "hotel", "bed_and_breakfast": "hotel", "campground": "nature",
    "shopping_mall": "shopping", "market": "shopping", "store": "shopping",
    "department_store": "shopping", "clothing_store": "shopping", "book_store": "shopping",
    "night_club": "nightlife", "bar": "nightlife", "pub": "nightlife", "casino": "nightlife",
    "historical_landmark": "historic", "historical_place": "historic", "monument": "historic",
    "cultural_landmark": "historic", "castle": "historic", "fort": "historic",
    "tourist_attraction": "attraction", "amusement_park": "attraction", "zoo": "attraction",
    "aquarium": "attraction", "water_park": "attraction", "landmark": "attraction",
}  # fmt: skip
# OSM (class, type) -> category; ("historic", "*") etc. match any type of the class.
OSM_CATEGORY: dict[tuple[str, str], str] = {
    ("tourism", "museum"): "museum", ("tourism", "gallery"): "museum",
    ("tourism", "viewpoint"): "viewpoint", ("tourism", "attraction"): "attraction",
    ("tourism", "zoo"): "attraction", ("tourism", "theme_park"): "attraction",
    ("tourism", "aquarium"): "attraction", ("tourism", "hotel"): "hotel",
    ("tourism", "guest_house"): "hotel", ("tourism", "hostel"): "hotel",
    ("tourism", "motel"): "hotel", ("tourism", "camp_site"): "nature",
    ("leisure", "resort"): "resort", ("leisure", "beach_resort"): "beach",
    ("amenity", "restaurant"): "restaurant", ("amenity", "fast_food"): "restaurant",
    ("amenity", "food_court"): "restaurant", ("amenity", "cafe"): "cafe",
    ("amenity", "bar"): "nightlife", ("amenity", "pub"): "nightlife",
    ("amenity", "nightclub"): "nightlife", ("amenity", "place_of_worship"): "religious",
    ("leisure", "park"): "park", ("leisure", "garden"): "park",
    ("leisure", "playground"): "park", ("leisure", "water_park"): "attraction",
    ("leisure", "nature_reserve"): "nature", ("natural", "beach"): "beach",
    ("natural", "*"): "nature", ("historic", "*"): "historic", ("shop", "*"): "shopping",
    ("boundary", "national_park"): "nature",
}  # fmt: skip


def google_category(primary: str | None, types: Sequence[str]) -> str:
    for t in ([primary] if primary else []) + list(types):
        if t in GOOGLE_CATEGORY:
            return GOOGLE_CATEGORY[t]
    return "other"


def osm_category(cls: str | None, typ: str | None, tags: Mapping[str, str] | None = None) -> str:
    tags = tags or {}
    if cls == "amenity" and typ == "place_of_worship":
        return (
            "temple"
            if tags.get("religion") in ("hindu", "buddhist", "jain", "sikh")
            else ("religious")
        )
    if cls is None:
        return "other"
    return OSM_CATEGORY.get((cls, typ or ""), OSM_CATEGORY.get((cls, "*"), "other"))


_OSM_DAYS = {"Mo": 1, "Tu": 2, "We": 3, "Th": 4, "Fr": 5, "Sa": 6, "Su": 0}
_OSM_ORDER = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
_OSM_RULE = re.compile(
    r"^(?P<days>(?:Mo|Tu|We|Th|Fr|Sa|Su)(?:-(?:Mo|Tu|We|Th|Fr|Sa|Su))?"
    r"(?:,(?:Mo|Tu|We|Th|Fr|Sa|Su)(?:-(?:Mo|Tu|We|Th|Fr|Sa|Su))?)*)?\s*"
    r"(?P<times>(?:[0-2]\d:[0-5]\d-[0-2]\d:[0-5]\d)(?:,[0-2]\d:[0-5]\d-[0-2]\d:[0-5]\d)*|off)$"
)


def _osm_days(spec: str | None) -> list[str]:
    if not spec:
        return list(_OSM_ORDER)
    out: list[str] = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        i = _OSM_ORDER.index(a)
        j = _OSM_ORDER.index(b) if b else i
        k = i
        while True:
            if _OSM_ORDER[k] not in out:
                out.append(_OSM_ORDER[k])
            if k == j:
                break
            k = (k + 1) % 7
    return out


def osm_opening_hours(raw: str | None) -> dict[str, Any] | None:
    """The common subset of OSM `opening_hours` ("24/7", "Mo-Fr 09:00-17:00; Sa 10:00-14:00",
    "Mo-Su 06:00-12:00,16:00-21:00", "Su off") as Google-style periods (day 0 = Sunday).
    Anything else keeps the raw text in weekday_text with no periods (unknown hours)."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()[:255]
    if text == "24/7":
        return {"weekday_text": [text], "periods": [{"open": {"day": 0, "time": "00:00"},
                                                       "close": None}]}  # fmt: skip
    days: dict[str, list[tuple[int, int]]] = {}
    for rule in (r.strip() for r in text.split(";")):
        if not rule:
            continue
        m = _OSM_RULE.match(rule)
        if m is None:
            return {"weekday_text": [text], "periods": []}
        names = _osm_days(m.group("days"))
        if m.group("times") == "off":
            for d in names:
                days[d] = []
            continue
        spans = []
        for span in m.group("times").split(","):
            a, b = span.split("-")
            sa, sb = clock_minutes(a), clock_minutes(b if b != "24:00" else "23:59")
            if sa is None or sb is None:
                return {"weekday_text": [text], "periods": []}
            spans.append((sa, sb if b != "24:00" else 1440))
        for d in names:
            days[d] = spans
    periods = []
    for d in _OSM_ORDER:
        for a, b in days.get(d, []):
            od = _OSM_DAYS[d]
            cd, ct = (od, b) if b > a else ((od + 1) % 7, b)
            if ct >= 1440:
                cd, ct = (od + 1) % 7, 0
            periods.append({"open": {"day": od, "time": clock_text(a)},
                            "close": {"day": cd, "time": clock_text(ct)}})  # fmt: skip
    return {"weekday_text": [r.strip() for r in text.split(";") if r.strip()], "periods": periods}


__all__ = [
    "CheckedUrl",
    "LinkError",
    "NamedPoint",
    "ParsedLink",
    "StopInfo",
    "canonical_url",
    "centroid",
    "check_maps_url",
    "detect_conflicts",
    "filter_candidates",
    "find_duplicate",
    "google_category",
    "haversine_km",
    "is_duplicate",
    "is_open",
    "leg",
    "normalise_name",
    "order_points",
    "osm_category",
    "osm_opening_hours",
    "parse_maps_url",
    "suggest_slots",
    "travel_estimate",
]
