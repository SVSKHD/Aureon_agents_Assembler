"""Places to Visit, pure logic and provider adapters (docs/50-places.md). No database, no
network (respx + a fake resolver), no AI.

- Maps links: every supported form, the allow-list, malicious URLs, short links through
  mocked redirects (Location header only, every hop re-checked, public DNS only, ≤ 5 hops).
- Duplicates, haversine, travel estimates, visit order, opening hours, conflicts, candidate
  filtering, and day / time-window suggestions that never leave the trip's dates.
- Google, Nominatim, Overpass, Wikidata / Commons adapters against mocked HTTP.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import socket
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
import respx

from app.core.config import Settings
from app.places import links, pure
from app.places.providers import (
    COMMONS,
    GOOGLE_PLACES,
    NOMINATIM,
    OVERPASS,
    WIKIDATA,
    Cache,
    ProviderError,
    Providers,
    google_place,
)
from app.places.settings import PlacesSettings

PUBLIC_IP = "93.184.216.34"
PLACE_URL = (
    "https://www.google.com/maps/place/Meenakshi+Amman+Temple/@9.9190,78.1190,17z/"
    "data=!3m1!4b1!4m6!3m5!1s0x3b00c58461cf6b4b:0x5a9a4c8e9bfb7d2c!8m2!3d9.9195045"
    "!4d78.1193418!16s%2Fm%2F02qvz8"
)
GID = "ChIJLU7jZClu5kcR4PcOOO6p3I0"


# --- Maps links ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "want"),
    [
        (
            PLACE_URL,
            {
                "name": "Meenakshi Amman Temple",
                "lat": 9.9195045,
                "lng": 78.1193418,
                "cid": str(0x5A9A4C8E9BFB7D2C),
                "precision": "feature",
            },
        ),
        # The @ viewport is used only when there is no !3d/!4d.
        (
            "https://www.google.com/maps/place/Gandhi+Museum/@9.93,78.139,15z",
            {"name": "Gandhi Museum", "lat": 9.93, "lng": 78.139, "precision": "name_coords"},
        ),
        (
            "https://www.google.com/maps/place/Eiffel/data=!4m2!3m1!19s" + GID,
            {"name": "Eiffel", "place_id": GID, "precision": "place_id"},
        ),
        (
            "https://maps.google.com/?cid=6528614785212972332",
            {"cid": "6528614785212972332", "precision": "feature"},
        ),
        (
            "https://maps.google.com/maps?q=Charminar,+Hyderabad",
            {"name": "Charminar, Hyderabad", "precision": "name"},
        ),
        (
            "https://maps.google.co.in/maps?q=12.9716,77.5946",
            {"lat": 12.9716, "lng": 77.5946, "precision": "coords"},
        ),
        (
            "https://www.google.com/maps/search/?api=1&query=Eiffel%20Tower&query_place_id=" + GID,
            {"name": "Eiffel Tower", "place_id": GID, "precision": "place_id"},
        ),
        (
            "https://www.google.com/maps?ftid=0x3b00c58461cf6b4b:0x5a9a4c8e9bfb7d2c",
            {"feature_id": "0x3b00c58461cf6b4b:0x5a9a4c8e9bfb7d2c", "precision": "feature"},
        ),
        (
            "https://www.google.com/maps/@48.8584,2.2945,17z",
            {"lat": 48.8584, "lng": 2.2945, "precision": "coords"},
        ),
        (
            "www.google.de/maps/place/K%C3%B6lner+Dom/@50.9413,6.9583,17z",
            {"name": "Kölner Dom", "lat": 50.9413, "precision": "name_coords"},
        ),
        (
            "https://google.com.au/maps/place/Opera/@-33.8568,151.2153,17z",
            {"lat": -33.8568, "lng": 151.2153},
        ),
    ],
)
def test_parse_supported_links(url: str, want: dict[str, Any]) -> None:
    got = pure.parse_maps_url(url).as_dict()
    for k, v in want.items():
        assert got[k] == v, (k, got)


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("http://maps.google.com/?q=x", "url_not_allowed"),
        ("ftp://maps.google.com/x", "invalid_url"),
        ("javascript:alert(1)", "invalid_url"),
        ("https://maps.google.com@evil.com/maps", "url_not_allowed"),
        ("https://user:pw@maps.google.com/maps", "url_not_allowed"),
        ("https://maps.google.com:8443/maps", "url_not_allowed"),
        ("https://127.0.0.1/maps", "url_not_allowed"),
        ("https://[::1]/maps", "url_not_allowed"),
        ("https://2130706433/maps", "url_not_allowed"),
        ("https://0x7f.1/maps", "url_not_allowed"),
        ("https://evil.com/maps/place/x", "url_not_allowed"),
        ("https://maps.google.com.evil.com/maps", "url_not_allowed"),
        ("https://google.evil/maps", "url_not_allowed"),
        ("https://www.google.com/search?q=temples", "url_not_allowed"),
        ("https://goo.gl/abc", "url_not_allowed"),  # only goo.gl/maps/...
        ("https://maps.app.goo.gl/", "invalid_url"),
        ("https://www.google.com/maps/dir/A/B", "unsupported_url"),
        ("https://www.google.com/maps/search/temples+near+me", "unsupported_url"),
        ("https://www.google.com/maps", "unsupported_url"),
        ("https://maps.google.com/?cid=notanumber", "unsupported_url"),
        ("https://maps.google.com/?q=" + "x" * 2100, "invalid_url"),
        ("https://maps.google.com/ q", "invalid_url"),
        ("https://maps.google.com/\\@evil.com", "invalid_url"),
        ("", "invalid_url"),
    ],
)
def test_refused_links(url: str, code: str) -> None:
    with pytest.raises(pure.LinkError) as e:
        pure.parse_maps_url(url)
    assert e.value.code == code, e.value.message
    assert e.value.status == (400 if code == "url_not_allowed" else 422)


def test_short_links_are_only_checked_here() -> None:
    for url in ("https://maps.app.goo.gl/AbC123", "https://goo.gl/maps/xyz"):
        assert pure.check_maps_url(url).kind == "short"
        with pytest.raises(pure.LinkError) as e:
            pure.parse_maps_url(url)
        assert e.value.code == "unsupported_url"


def test_canonical_url() -> None:
    assert pure.canonical_url("Eiffel Tower", None, None, GID) == (
        "https://www.google.com/maps/search/?api=1&query=Eiffel%20Tower&query_place_id=" + GID
    )
    assert pure.canonical_url(None, 1.5, 2.5, None) == (
        "https://www.google.com/maps/search/?api=1&query=1.5%2C2.5"
    )
    assert pure.canonical_url(None, None, None, None) is None


# --- short links: Location header only ---------------------------------------------------


def _fake_dns(monkeypatch: pytest.MonkeyPatch, table: dict[str, list[str]]) -> list[str]:
    asked: list[str] = []

    async def getaddrinfo(self: Any, host: str, port: int, **kw: Any) -> list[tuple[Any, ...]]:
        asked.append(host)
        out = []
        for ip in table.get(host, [PUBLIC_IP]):
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            out.append((fam, socket.SOCK_STREAM, 6, "", (ip, port)))
        return out

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    return asked


async def test_short_link_reads_only_the_location_header(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _fake_dns(monkeypatch, {})
    with respx.mock(assert_all_called=True) as mock:
        hop = mock.get(f"https://{PUBLIC_IP}/AbC123").respond(
            302, headers={"Location": PLACE_URL}, content=b"<html>never read</html>"
        )
        full = await links.expand("https://maps.app.goo.gl/AbC123", user_agent="t")
    assert full == PLACE_URL and asked == ["maps.app.goo.gl"]
    req = hop.calls.last.request
    assert req.headers["host"] == "maps.app.goo.gl"
    assert req.extensions["sni_hostname"] == "maps.app.goo.gl"
    # The full Maps link is parsed, never fetched.
    assert pure.parse_maps_url(full).name == "Meenakshi Amman Temple"


async def test_short_link_chain_and_relative_location(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_dns(monkeypatch, {})
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"https://{PUBLIC_IP}/maps/old").respond(
            301, headers={"Location": "https://maps.app.goo.gl/New1"}
        )
        mock.get(f"https://{PUBLIC_IP}/New1").respond(
            302, headers={"Location": "https://maps.google.com/?cid=42"}
        )
        full = await links.expand("https://goo.gl/maps/old", user_agent="t")
    assert full == "https://maps.google.com/?cid=42"


@pytest.mark.parametrize(
    ("location", "code"),
    [
        ("https://evil.com/maps/place/x", "url_not_allowed"),
        ("http://maps.google.com/?q=x", "url_not_allowed"),
        ("https://169.254.169.254/latest/meta-data", "url_not_allowed"),
        ("https://maps.google.com@evil.com/", "url_not_allowed"),
    ],
)
async def test_short_link_redirect_off_the_allow_list(
    monkeypatch: pytest.MonkeyPatch, location: str, code: str
) -> None:
    _fake_dns(monkeypatch, {})
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"https://{PUBLIC_IP}/x").respond(302, headers={"Location": location})
        evil = mock.get(url__regex=r"https://(evil\.com|169\.254\.169\.254).*").respond(200)
        with pytest.raises(pure.LinkError) as e:
            await links.expand("https://maps.app.goo.gl/x", user_agent="t")
        assert not evil.called
    assert e.value.code == code


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.8", "100.64.1.1", "::1", "64:ff9b::a00:1"])
async def test_short_link_private_dns_is_refused(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    _fake_dns(monkeypatch, {"maps.app.goo.gl": [ip]})
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(302, headers={"Location": PLACE_URL})
        with pytest.raises(pure.LinkError) as e:
            await links.expand("https://maps.app.goo.gl/x", user_agent="t")
        assert not route.called  # nothing was sent
    assert e.value.code == "url_not_allowed"


async def test_short_link_too_many_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_dns(monkeypatch, {})
    with respx.mock() as mock:
        mock.get(f"https://{PUBLIC_IP}/loop").respond(
            302, headers={"Location": "https://maps.app.goo.gl/loop"}
        )
        with pytest.raises(links.ResolveFailed, match="more than 5"):
            await links.expand("https://maps.app.goo.gl/loop", user_agent="t")
        assert mock.routes[0].call_count == links.MAX_HOPS


async def test_short_link_without_redirect_or_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_dns(monkeypatch, {})
    with respx.mock() as mock:
        mock.get(f"https://{PUBLIC_IP}/ok").respond(200, content=b"<html>")
        mock.get(f"https://{PUBLIC_IP}/slow").mock(side_effect=httpx.ReadTimeout("slow"))
        for path in ("ok", "slow"):
            with pytest.raises(links.ResolveFailed):
                await links.expand(f"https://maps.app.goo.gl/{path}", user_agent="t")


async def test_short_link_overlong_location(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_dns(monkeypatch, {})
    with respx.mock() as mock:
        mock.get(f"https://{PUBLIC_IP}/big").respond(
            302, headers={"Location": "https://maps.google.com/?q=" + "a" * 3000}
        )
        with pytest.raises(pure.LinkError) as e:
            await links.expand("https://maps.app.goo.gl/big", user_agent="t")
    assert e.value.code == "invalid_url"


# --- names, distances, order ---------------------------------------------------------------


def test_normalise_and_duplicates() -> None:
    assert pure.normalise_name("  Kölner   Dóm! ") == "kolner dom"
    assert pure.normalise_name("Sri-Meenakshi (Temple)") == "sri meenakshi temple"
    a = pure.NamedPoint("a", "Kölner Dom", 50.94130, 6.95830)
    assert pure.is_duplicate(a, pure.NamedPoint("b", "kolner dom.", 50.94180, 6.95830))  # ~56 m
    assert not pure.is_duplicate(a, pure.NamedPoint("c", "Kölner Dom", 50.94210, 6.95830))  # ~89 m
    assert not pure.is_duplicate(a, pure.NamedPoint("d", "Kölner Dom", None, None))
    assert not pure.is_duplicate(a, pure.NamedPoint("e", "Other", 50.9413, 6.9583))
    g1 = pure.NamedPoint("g1", "X", None, None, "google", GID)
    assert pure.is_duplicate(g1, pure.NamedPoint("g2", "Y", 1, 1, "google", GID))
    assert not pure.is_duplicate(g1, pure.NamedPoint("o", "Y", 1, 1, "osm", GID))
    assert pure.find_duplicate(a, [g1, pure.NamedPoint("b", "KOLNER DOM", 50.9413, 6.9583)]) == "b"


def test_haversine_and_estimates() -> None:
    # Paris → London ≈ 343.5 km
    assert pure.haversine_km(48.8566, 2.3522, 51.5074, -0.1278) == pytest.approx(343.5, abs=1)
    assert pure.haversine_km(0, 0, 0, 0) == 0
    assert pure.travel_estimate(0) == (0.0, 0, "none")
    road, minutes, mode = pure.travel_estimate(0.5)
    assert (road, mode) == (0.65, "walk") and minutes == 9
    road, minutes, mode = pure.travel_estimate(10)
    assert (road, mode, minutes) == (13.0, "drive", 26)
    leg = pure.leg((9.9195, 78.1193), (9.93, 78.139))
    assert leg["estimate"] is True and leg["method"] == "haversine"


def test_order_points_is_short_and_deterministic() -> None:
    pts = [("a", 0.0, 0.0), ("d", 0.0, 3.0), ("b", 0.0, 1.0), ("x", None, None), ("c", 0.0, 2.0)]
    assert pure.order_points(pts) == ["a", "b", "c", "d", "x"]
    assert pure.order_points(pts, start=(0.0, 3.1)) == ["d", "c", "b", "a", "x"]
    assert pure.order_points(pts) == pure.order_points(list(pts))
    assert pure.order_points([("only", 1.0, 1.0)]) == ["only"]
    # 2-opt untangles a crossing path that nearest neighbour leaves.
    square = [("p1", 0.0, 0.0), ("p2", 1.0, 1.0), ("p3", 0.0, 1.0), ("p4", 1.0, 0.0)]
    out = pure.order_points(square)
    path = sum(
        pure.haversine_km(
            *dict((p[0], p[1:]) for p in square)[u], *dict((p[0], p[1:]) for p in square)[v]
        )  # type: ignore[misc]
        for u, v in itertools.pairwise(out)
    )
    assert path < 340  # three sides of the square (~333 km), never a diagonal


# --- opening hours, conflicts, slots -------------------------------------------------------

MON_FRI = pure.osm_opening_hours("Mo-Fr 09:00-17:00")
MONDAY = date(2030, 3, 4)
SATURDAY = date(2030, 3, 9)


def test_opening_hours() -> None:
    assert pure.is_open(MON_FRI, MONDAY, 9 * 60, 60) is True
    assert pure.is_open(MON_FRI, MONDAY, 16 * 60 + 30, 60) is False  # runs past closing
    assert pure.is_open(MON_FRI, SATURDAY, 10 * 60, 30) is False
    assert pure.is_open(MON_FRI, SATURDAY, None) is False
    assert pure.is_open(MON_FRI, MONDAY, None) is True
    assert pure.is_open(None, MONDAY, 600) is None
    late = pure.osm_opening_hours("Mo-Su 18:00-02:00")
    assert pure.is_open(late, date(2030, 3, 5), 60, 30) is True  # Tuesday 01:00, from Monday
    assert pure.is_open(pure.osm_opening_hours("24/7"), SATURDAY, 200, 600) is True
    unknown = pure.osm_opening_hours("sunrise-sunset")
    assert unknown == {"weekday_text": ["sunrise-sunset"], "periods": []}
    assert pure.is_open(unknown, MONDAY, 600) is None
    sat = pure.osm_opening_hours("Mo-Fr 09:00-17:00; Sa 10:00-14:00; Su off")
    assert pure.is_open(sat, SATURDAY, 11 * 60, 60) is True


def _stop(
    i: str, day: date | None, pos: int, t: str | None = None, d: int | None = None, **kw: Any
) -> pure.StopInfo:
    return pure.StopInfo(id=i, day=day, position=pos, time=t, duration_min=d, name=i, **kw)


def test_conflicts() -> None:
    start, end = MONDAY, MONDAY + timedelta(days=1)
    stops = [
        _stop("a", MONDAY, 0, "10:00", 90, lat=9.9195, lng=78.1193),
        _stop("b", MONDAY, 1, "11:00", 30, lat=9.93, lng=78.139),  # overlaps a
        _stop("c", MONDAY, 2, "11:35", 30, lat=10.30, lng=78.50),  # far: tight transfer from b
        _stop("d", SATURDAY, 0, "10:00", 60),  # outside the trip
        _stop("e", MONDAY + timedelta(days=1), 0, "18:00", 60, opening_hours=MON_FRI),
        _stop("f", MONDAY, 3, "08:00", 60, status="skipped"),  # ignored
        _stop("u", None, 0),  # unscheduled: never a conflict
    ]
    found = pure.detect_conflicts(stops, start, end)
    kinds = [(c["kind"], c["stop_ids"]) for c in found]
    assert ("outside_trip", ["d"]) in kinds
    assert ("overlap", ["a", "b"]) in kinds
    assert ("tight_transfer", ["b", "c"]) in kinds
    assert ("closed", ["e"]) in kinds
    assert not any("f" in ids or "u" in ids for _, ids in kinds)
    full = [_stop(f"s{i}", MONDAY, i, None, 200) for i in range(4)]
    assert [c["kind"] for c in pure.detect_conflicts(full, start, end)] == ["overfull_day"]
    assert pure.detect_conflicts(full, start, end, day_capacity_min=900) == []


@pytest.mark.parametrize("seed", range(6))
def test_slots_never_leave_the_trip_or_free_time(seed: int) -> None:
    start = date(2031, 1, 1) + timedelta(days=seed * 7)
    end = start + timedelta(days=seed % 3)
    stops = [
        _stop("a", start, 0, "09:00", 120),
        _stop("b", start, 1, "14:00", 60),
        _stop("c", end, 0, None, 300),
        _stop("x", start - timedelta(days=1), 0, "10:00", 60),  # before the trip
    ]
    wants: list[Any] = [None, MON_FRI, None, None, None, None]
    slots = pure.suggest_slots(start, end, stops, wants)
    busy: dict[date, list[tuple[int, int]]] = {start: [(540, 660), (840, 900)]}
    for day, window in slots:
        if day is None:
            assert window is None
            continue
        assert start <= day <= end
        assert window is not None
        s, e = pure.clock_minutes(window["start"]), pure.clock_minutes(window["end"])
        assert s is not None and e is not None
        assert pure.DAY_START_MIN <= s < e <= pure.DAY_END_MIN
        for bs, be in busy.get(day, []):
            assert e <= bs or s >= be, (day, window)
        busy.setdefault(day, []).append((s, e))


def test_slots_without_dates_or_room_are_null() -> None:
    assert pure.suggest_slots(None, None, [], [None]) == [(None, None)]
    assert pure.suggest_slots(MONDAY, None, [], [None]) == [(None, None)]
    packed = [_stop("p", MONDAY, 0, "09:00", 11 * 60)]
    assert pure.suggest_slots(MONDAY, MONDAY, packed, [None]) == [(None, None)]
    assert pure.suggest_slots(MONDAY, MONDAY, [], [None], prefer_day=SATURDAY) == [(None, None)]
    # Closed all day on the only trip day: no window.
    assert pure.suggest_slots(SATURDAY, SATURDAY, [], [MON_FRI]) == [(None, None)]
    day, window = pure.suggest_slots(MONDAY, MONDAY, [], [MON_FRI])[0]
    assert day == MONDAY and window == {"start": "09:00", "end": "10:00"}


def test_filter_candidates() -> None:
    center = (9.92, 78.12)
    cands = [
        {"key": "c1", "name": "Palace", "lat": 9.9149, "lng": 78.1238, "rating": 4.5},
        {"key": "c2", "name": "Far", "lat": 11.0, "lng": 78.0, "rating": 5.0},
        {"key": "c3", "name": "Saved Temple", "lat": 9.9195, "lng": 78.1193},
        {
            "key": "c4",
            "name": "Gone",
            "lat": 9.92,
            "lng": 78.12,
            "business_status": "CLOSED_PERMANENTLY",
        },
        {"key": "c5", "name": "No location"},
        {
            "key": "c6",
            "name": "Popular",
            "lat": 9.921,
            "lng": 78.121,
            "rating": 4.6,
            "rating_count": 90_000,
        },
        {"key": "c7", "name": "Palace", "lat": 9.91495, "lng": 78.12385, "rating": 4.0},  # dup c1
    ]
    exclude = [pure.NamedPoint("p", "saved temple", 9.9195, 78.1193)]
    kept, dropped = pure.filter_candidates(cands, exclude, center, 15)
    assert [k["key"] for k in kept] == ["c6", "c1"]
    assert dropped == {"duplicate": 2, "distance": 1, "closed": 1, "rating": 0, "no_location": 1}
    gems, _ = pure.filter_candidates(
        cands, exclude, center, 15, min_rating=4.2, max_rating_count=300
    )
    assert [k["key"] for k in gems] == ["c1"]


def test_categories() -> None:
    assert pure.google_category("hindu_temple", []) == "temple"
    assert pure.google_category(None, ["point_of_interest", "museum"]) == "museum"
    assert pure.google_category(None, ["unknown"]) == "other"
    assert pure.osm_category("amenity", "place_of_worship", {"religion": "hindu"}) == "temple"
    assert pure.osm_category("amenity", "place_of_worship", {"religion": "christian"}) == (
        "religious"
    )
    assert pure.osm_category("historic", "castle") == "historic"
    assert pure.osm_category("tourism", "viewpoint") == "viewpoint"


# --- provider adapters ---------------------------------------------------------------------


def _settings(settings: Settings, **over: Any) -> PlacesSettings:
    """Places settings for the provider adapters (app/places/settings.py)."""
    return PlacesSettings().model_copy(update=over)


class FakeRedis:
    """Enough of redis.asyncio for the provider cache, the Nominatim slot and Overpass lock."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.sets: list[tuple[str, dict[str, Any]]] = []

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def set(
        self, key: str, value: Any, ex: int | None = None, px: int | None = None, nx: bool = False
    ) -> bool:
        self.sets.append((key, {"ex": ex, "px": px, "nx": nx}))
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def pttl(self, key: str) -> int:
        return 10

    async def exists(self, *keys: str) -> int:
        return sum(1 for k in keys if k in self.data)

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


GOOGLE_PLACE = {
    "id": GID,
    "displayName": {"text": "Eiffel Tower"},
    "formattedAddress": "Av. Gustave Eiffel, 75007 Paris",
    "location": {"latitude": 48.8584, "longitude": 2.2945},
    "types": ["tourist_attraction", "point_of_interest"],
    "primaryType": "tourist_attraction",
    "rating": 4.7,
    "userRatingCount": 300000,
    "regularOpeningHours": {
        "periods": [
            {
                "open": {"day": d, "hour": 9, "minute": 30},
                "close": {"day": d, "hour": 23, "minute": 45},
            }
            for d in range(7)
        ],
        "weekdayDescriptions": ["Monday: 9:30 AM - 11:45 PM"],
    },
    "websiteUri": "https://www.toureiffel.paris/",
    "internationalPhoneNumber": "+33 892 70 12 39",
    "photos": [
        {
            "name": f"places/{GID}/photos/AelY_CXphoto0001",
            "widthPx": 4000,
            "heightPx": 3000,
            "authorAttributions": [
                {"displayName": "A. Photographer", "uri": "https://maps.google.com/maps/contrib/1"}
            ],
        }
    ],
}


def test_google_place_mapping_keeps_no_photo_name_outside_ref() -> None:
    p = google_place(GOOGLE_PLACE)
    assert p is not None and p.category == "attraction" and p.rating == 4.7
    assert p.canonical_url and "query_place_id=" + GID in p.canonical_url
    assert p.opening_hours and p.opening_hours["periods"][0]["open"] == {"day": 0, "time": "09:30"}
    ph = p.photos[0]
    assert ph["key"] == "g0" and ph["source"] == "google" and ph["width"] == 4000
    assert ph["attribution"]["author"] == "A. Photographer"
    assert "Google Maps" in ph["attribution"]["text"] and ph["ref"].startswith("places/")
    assert google_place({"id": "../../etc"}) is None  # ids are validated before any use


async def test_google_details_search_and_photo(settings: Settings) -> None:
    s = _settings(settings, GOOGLE_MAPS_API_KEY="AIza-test-key")
    redis = FakeRedis()
    async with httpx.AsyncClient() as http:
        prov = Providers(s, http, redis)
        assert prov.google is not None and prov.name == "google"
        with respx.mock(assert_all_called=True) as mock:
            details = mock.get(f"{GOOGLE_PLACES}/places/{GID}").respond(200, json=GOOGLE_PLACE)
            ids = mock.post(f"{GOOGLE_PLACES}/places:searchText").respond(
                200, json={"places": [{"id": GID}]}
            )
            media = mock.get(f"{GOOGLE_PLACES}/places/{GID}/photos/AelY_CXphoto0001/media").respond(
                200, json={"photoUri": "https://lh3.googleusercontent.com/p/abc=w800"}
            )
            parsed = pure.parse_maps_url("https://maps.google.com/maps?q=Eiffel+Tower")
            found = await prov.resolve(parsed)
            assert found.provider_place_id == GID and found.confidence == "nearby"
            assert ids.calls.last.request.headers["x-goog-fieldmask"] == "places.id"
            assert json.loads(ids.calls.last.request.content)["textQuery"] == "Eiffel Tower"
            req = details.calls.last.request
            assert req.headers["x-goog-api-key"] == "AIza-test-key"
            assert "photos" in req.headers["x-goog-fieldmask"]
            uri = await prov.google.photo_uri(found.photos[0]["ref"], 800)
            assert uri == "https://lh3.googleusercontent.com/p/abc=w800"
            assert media.calls.last.request.url.params["skipHttpRedirect"] == "true"
            # photoUri is cached in Redis for at most an hour, never longer.
            cached = [o for k, o in redis.sets if k.startswith("places:gphoto:")]
            assert cached and all(o["ex"] <= 3600 for o in cached)
            assert await prov.google.photo_uri(found.photos[0]["ref"], 800) == uri
            assert media.call_count == 1


async def test_google_errors_fall_back_to_osm(settings: Settings) -> None:
    s = _settings(settings, GOOGLE_MAPS_API_KEY="AIza-test-key", NOMINATIM_CONTACT="ops@x.test")
    async with httpx.AsyncClient() as http:
        prov = Providers(s, http, FakeRedis())
        with respx.mock(assert_all_called=True) as mock:
            mock.post(f"{GOOGLE_PLACES}/places:searchText").respond(403, json={"error": {}})
            nom = mock.get(f"{NOMINATIM}/search").respond(
                200,
                json=[
                    {
                        "osm_type": "way",
                        "osm_id": 5013364,
                        "lat": "48.8582",
                        "lon": "2.2945",
                        "category": "tourism",
                        "type": "attraction",
                        "name": "Tour Eiffel",
                        "display_name": "Tour Eiffel, Paris",
                        "extratags": {
                            "opening_hours": "Mo-Su 09:30-23:45",
                            "website": "https://www.toureiffel.paris",
                        },
                    }
                ],
            )
            found = await prov.resolve(
                pure.parse_maps_url(
                    "https://www.google.com/maps/place/Tour+Eiffel/@48.858,2.294,15z"
                )
            )
        assert found.provider == "osm" and found.provider_place_id == "W5013364"
        assert found.attribution == "© OpenStreetMap contributors"
        assert found.opening_hours and len(found.opening_hours["periods"]) == 7
        ua = nom.calls.last.request.headers["user-agent"]
        assert ua.startswith("AureonAgentsAssembler/1.0") and "ops@x.test" in ua
        assert nom.calls.last.request.url.params["bounded"] == "1"


async def test_resolve_without_any_provider_returns_the_parsed_place(settings: Settings) -> None:
    s = _settings(settings, GOOGLE_MAPS_API_KEY=None, PLACES_OSM_ENABLED=False)
    async with httpx.AsyncClient() as http:
        prov = Providers(s, http, None)
        with pytest.raises(ProviderError) as e:
            await prov.resolve(pure.parse_maps_url(PLACE_URL))
    d = e.value.detail()
    assert e.value.status == 424 and d["code"] == "provider_not_configured"
    assert d["parsed"]["name"] == "Meenakshi Amman Temple" and d["parsed"]["lat"] == 9.9195045


async def test_nominatim_is_cached_and_paced(settings: Settings) -> None:
    redis = FakeRedis()
    async with httpx.AsyncClient() as http:
        prov = Providers(_settings(settings, GOOGLE_MAPS_API_KEY=None), http, redis)
        assert prov.osm is not None
        with respx.mock() as mock:
            rev = mock.get(f"{NOMINATIM}/reverse").respond(
                200,
                json={
                    "osm_type": "node",
                    "osm_id": 1,
                    "lat": "9.9",
                    "lon": "78.1",
                    "category": "amenity",
                    "type": "place_of_worship",
                    "name": "Kovil",
                    "extratags": {"religion": "hindu", "wikidata": "Q1"},
                },
            )
            a = await prov.osm.reverse(9.9, 78.1)
            b = await prov.osm.reverse(9.9, 78.1)
        assert a and b and a.category == "temple" and a.wikidata == "Q1"
        assert rev.call_count == 1  # the second answer came from the cache
        slots = [o for k, o in redis.sets if k == "places:nominatim:slot"]
        assert slots == [{"ex": None, "px": 1000, "nx": True}]  # one request a second, app-wide
        cache = [
            o
            for k, o in redis.sets
            if k.startswith("places:nominatim:") and k != "places:nominatim:slot"
        ]
        assert cache[0]["ex"] == 7 * 24 * 3600


async def test_nominatim_slot_busy_is_rate_limited(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.places import providers as mod

    redis = FakeRedis()
    redis.data["places:nominatim:slot"] = "1"  # someone else holds the slot
    monkeypatch.setattr(mod, "NOMINATIM_MAX_WAIT_S", 0.05)
    async with httpx.AsyncClient() as http:
        prov = Providers(_settings(settings, GOOGLE_MAPS_API_KEY=None), http, redis)
        with respx.mock(assert_all_called=False) as mock:
            route = mock.get(f"{NOMINATIM}/search").respond(200, json=[])
            with pytest.raises(ProviderError) as e:
                await prov.osm.search("x", None, None, 3)  # type: ignore[union-attr]
            assert not route.called
    assert e.value.code == "rate_limited"


async def test_overpass_lock_backoff_and_parse(settings: Settings) -> None:
    redis = FakeRedis()
    async with httpx.AsyncClient() as http:
        prov = Providers(_settings(settings, GOOGLE_MAPS_API_KEY=None), http, redis)
        assert prov.osm is not None
        with respx.mock() as mock:
            route = mock.post(OVERPASS).mock(
                side_effect=[
                    httpx.Response(429),
                    httpx.Response(
                        200,
                        json={
                            "elements": [
                                {
                                    "type": "node",
                                    "id": 7,
                                    "lat": 9.91,
                                    "lon": 78.12,
                                    "tags": {"name": "Palace", "historic": "palace"},
                                },
                                {
                                    "type": "way",
                                    "id": 8,
                                    "center": {"lat": 9.92, "lon": 78.13},
                                    "tags": {"name": "Park", "leisure": "park", "wikidata": "Q9"},
                                },
                                {"type": "node", "id": 9, "lat": 9.9, "lon": 78.1, "tags": {}},
                            ]
                        },
                    ),
                ]
            )
            with pytest.raises(ProviderError) as e:
                await prov.osm.overpass((9.92, 78.12), 5000, "general", 10)
            assert (
                e.value.code == "provider_unavailable" and "places:overpass:backoff" in redis.data
            )
            assert "places:overpass:lock" not in redis.data  # released after the call
            with pytest.raises(ProviderError):  # backing off: nothing is sent
                await prov.osm.overpass((9.92, 78.12), 5000, "general", 10)
            assert route.call_count == 1
            del redis.data["places:overpass:backoff"]
            found = await prov.osm.overpass((9.92, 78.12), 50_000, "general", 10)
        assert [p.provider_place_id for p in found] == ["N7", "W8"]
        assert [p.category for p in found] == ["historic", "park"]
        body = route.calls.last.request.content.decode()
        assert "around%3A10000" in body  # the radius is capped for Overpass


async def test_commons_photo_from_wikidata(settings: Settings) -> None:
    async with httpx.AsyncClient() as http:
        prov = Providers(_settings(settings, GOOGLE_MAPS_API_KEY=None), http, FakeRedis())
        assert prov.osm is not None
        with respx.mock(assert_all_called=True) as mock:
            mock.get(WIKIDATA).respond(
                200,
                json={
                    "claims": {
                        "P18": [{"mainsnak": {"datavalue": {"value": "Meenakshi Temple.jpg"}}}]
                    }
                },
            )
            mock.get(COMMONS).respond(
                200,
                json={
                    "query": {
                        "pages": {
                            "1": {
                                "imageinfo": [
                                    {
                                        "thumburl": "https://upload.wikimedia.org/thumb/800px.jpg",
                                        "thumbwidth": 800,
                                        "thumbheight": 600,
                                        "extmetadata": {
                                            "Artist": {"value": "<a href='x'>Jane Doe</a>"},
                                            "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                            "LicenseUrl": {
                                                "value": "https://creativecommons.org/licenses/by-sa/4.0"
                                            },
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
            )
            photo = await prov.osm.commons_photo("Q1")
        assert photo is not None and photo["source"] == "commons"
        assert photo["file"] == "Meenakshi Temple.jpg"
        assert photo["attribution"]["author"] == "Jane Doe"
        assert photo["attribution"]["license"] == "CC BY-SA 4.0"
        assert photo["attribution"]["license_url"].startswith("https://creativecommons.org/")
        assert await prov.osm.commons_photo("not-a-qid") is None


async def test_cache_key_is_hashed() -> None:
    k = Cache.key("nominatim", "search", {"q": "secret place"})
    assert "secret" not in k and k.startswith("places:nominatim:")
