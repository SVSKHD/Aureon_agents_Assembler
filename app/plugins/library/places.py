"""Places plugins (docs/50-places.md): the deterministic half of Places to Visit and the Trip
Assistant, registered as built-ins so workflows and the Observatory can name them.

Every handler is a thin wrapper of app/places/pure.py, which the API services call directly:
Maps link parsing, duplicate detection, distances and travel estimates, visit order, trip
conflicts, opening hours, candidate filtering and day/time-window suggestions. No network,
no database, no AI, no clock: the provider lookups and the model call stay in the services
(a plugin handler may not import them; tests/test_plugins_library_unit.py)."""

from __future__ import annotations

import itertools
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field

from app.places import pure
from app.plugins.contract import Category, PluginContext, Strict
from app.plugins.library.common import fail, make
from app.plugins.library.types import SMALL

# The Places capabilities. Kept here, not in types.CAPABILITIES: types.py is in the integrity
# closure of every released built-in, so adding to it would change all their checksums.
PLACES_CAPABILITIES: frozenset[str] = frozenset(
    {
        "geo.parse.maps_url",
        "geo.distance",
        "geo.route.order",
        "geo.dedupe",
        "geo.hours.check",
        "trip.conflicts",
        "trip.candidates.filter",
        "trip.schedule.suggest",
    }
)

Lat = Annotated[float, Field(ge=-90, le=90)]
Lng = Annotated[float, Field(ge=-180, le=180)]
Clock = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
Id = Annotated[str, Field(min_length=1, max_length=64)]
Name = Annotated[str, Field(max_length=200)]
MAX_POINTS = 200


class DayTime(Strict):
    day: int = Field(ge=0, le=6, description="0 = Sunday (Google's convention)")
    time: Clock


class Period(Strict):
    open: DayTime
    close: DayTime | None = None


class OpeningHours(Strict):
    weekday_text: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=14
    )
    periods: list[Period] = Field(default_factory=list, max_length=50)


def _hours(h: OpeningHours | None) -> dict[str, Any] | None:
    return None if h is None else h.model_dump(mode="json")


# --- maps link parsing ----------------------------------------------------------------------


class UrlInput(Strict):
    url: str = Field(min_length=1, max_length=pure.MAX_URL_CHARS)


class ParsedOut(Strict):
    kind: Literal["short", "maps"]
    host: str
    name: str | None
    lat: float | None
    lng: float | None
    place_id: str | None
    cid: str | None
    feature_id: str | None
    precision: str


def parse_maps_link(ctx: PluginContext, inp: UrlInput, cfg: Strict) -> ParsedOut:
    try:
        checked = pure.check_maps_url(inp.url)
        if checked.kind == "short":
            return ParsedOut(
                kind="short", host=checked.host, name=None, lat=None, lng=None, place_id=None,
                cid=None, feature_id=None, precision="short_link",
            )  # fmt: skip
        p = pure.parse_maps_url(inp.url)
    except pure.LinkError as exc:
        fail(exc.code, exc.message)
    return ParsedOut(kind="maps", host=checked.host, name=p.name, lat=p.lat, lng=p.lng,
                     place_id=p.place_id, cid=p.cid, feature_id=p.feature_id,
                     precision=p.precision)  # fmt: skip


# --- points: legs, order, duplicates --------------------------------------------------------


class Point(Strict):
    id: Id
    name: Name | None = None
    lat: Lat | None = None
    lng: Lng | None = None
    provider: Literal["google", "osm", "manual"] | None = None
    provider_place_id: Annotated[str, Field(max_length=300)] | None = None


class LatLng(Strict):
    lat: Lat
    lng: Lng


class PointsInput(Strict):
    points: list[Point] = Field(min_length=1, max_length=MAX_POINTS)
    start: LatLng | None = None


class LegOut(Strict):
    from_id: str
    to_id: str
    distance_km: float
    travel_min: int
    mode: str
    estimate: bool
    method: str


class LegsOut(Strict):
    legs: list[LegOut]


def travel_legs(ctx: PluginContext, inp: PointsInput, cfg: Strict) -> LegsOut:
    legs = []
    for a, b in itertools.pairwise(inp.points):
        if a.lat is None or a.lng is None or b.lat is None or b.lng is None:
            continue
        legs.append(LegOut(from_id=a.id, to_id=b.id, **pure.leg((a.lat, a.lng), (b.lat, b.lng))))
    return LegsOut(legs=legs)


class OrderOut(Strict):
    order: list[str]


def route_order(ctx: PluginContext, inp: PointsInput, cfg: Strict) -> OrderOut:
    start = (inp.start.lat, inp.start.lng) if inp.start else None
    return OrderOut(order=pure.order_points([(p.id, p.lat, p.lng) for p in inp.points], start))


class DedupeInput(Strict):
    candidates: list[Point] = Field(min_length=1, max_length=MAX_POINTS)
    existing: list[Point] = Field(default_factory=list, max_length=5000)


class DedupeConfig(Strict):
    radius_m: float = Field(default=pure.DUPLICATE_RADIUS_M, gt=0, le=1000)


class DuplicateOut(Strict):
    id: str
    duplicate_of: str | None


class DedupeOut(Strict):
    items: list[DuplicateOut]


def _named(p: Point) -> pure.NamedPoint:
    return pure.NamedPoint(p.id, p.name, p.lat, p.lng, p.provider, p.provider_place_id)


def dedupe_places(ctx: PluginContext, inp: DedupeInput, cfg: DedupeConfig) -> DedupeOut:
    existing = [_named(p) for p in inp.existing]
    return DedupeOut(
        items=[
            DuplicateOut(
                id=c.id, duplicate_of=pure.find_duplicate(_named(c), existing, cfg.radius_m)
            )
            for c in inp.candidates
        ]
    )


# --- trips: conflicts, hours, candidates, slots -------------------------------------------


class StopIn(Strict):
    id: Id
    day: date | None = None
    position: int = Field(default=0, ge=0, le=10_000)
    time: Clock | None = None
    duration_min: int | None = Field(default=None, ge=0, le=24 * 60)
    lat: Lat | None = None
    lng: Lng | None = None
    name: Name = ""
    opening_hours: OpeningHours | None = None
    status: Literal["planned", "visited", "skipped"] = "planned"


def _stops(stops: list[StopIn]) -> list[pure.StopInfo]:
    return [
        pure.StopInfo(
            id=s.id,
            day=s.day,
            position=s.position,
            time=s.time,
            duration_min=s.duration_min,
            lat=s.lat,
            lng=s.lng,
            name=s.name,
            opening_hours=_hours(s.opening_hours),
            status=s.status,
        )
        for s in stops
    ]


class ConflictsInput(Strict):
    start_date: date | None = None
    end_date: date | None = None
    stops: list[StopIn] = Field(default_factory=list, max_length=MAX_POINTS)


class ConflictsConfig(Strict):
    day_capacity_min: int = Field(default=pure.DAY_CAPACITY_MIN, ge=60, le=24 * 60)


class ConflictOut(Strict):
    kind: Literal["overlap", "outside_trip", "closed", "overfull_day", "tight_transfer"]
    stop_ids: list[str]
    day: date | None
    message: str


class ConflictsOut(Strict):
    conflicts: list[ConflictOut]


def trip_conflicts(ctx: PluginContext, inp: ConflictsInput, cfg: ConflictsConfig) -> ConflictsOut:
    found = pure.detect_conflicts(
        _stops(inp.stops), inp.start_date, inp.end_date, day_capacity_min=cfg.day_capacity_min
    )
    return ConflictsOut(conflicts=[ConflictOut(**c) for c in found])


class HoursInput(Strict):
    opening_hours: OpeningHours
    day: date
    time: Clock | None = None
    duration_min: int = Field(default=0, ge=0, le=24 * 60)


class HoursOut(Strict):
    open: bool | None


def hours_check(ctx: PluginContext, inp: HoursInput, cfg: Strict) -> HoursOut:
    return HoursOut(
        open=pure.is_open(
            _hours(inp.opening_hours), inp.day, pure.clock_minutes(inp.time), inp.duration_min
        )
    )


class Candidate(Strict):
    key: Id
    name: Name
    lat: Lat | None = None
    lng: Lng | None = None
    provider: Literal["google", "osm", "manual"] | None = None
    provider_place_id: Annotated[str, Field(max_length=300)] | None = None
    rating: float | None = Field(default=None, ge=0, le=5)
    rating_count: int | None = Field(default=None, ge=0)
    business_status: Annotated[str, Field(max_length=40)] | None = None


class CandidatesInput(Strict):
    candidates: list[Candidate] = Field(min_length=1, max_length=MAX_POINTS)
    exclude: list[Point] = Field(default_factory=list, max_length=5000)
    center: LatLng


class CandidatesConfig(Strict):
    radius_km: float = Field(default=15, gt=0, le=50)
    min_rating: float | None = Field(default=None, ge=0, le=5)
    max_rating_count: int | None = Field(default=None, ge=0)
    limit: int = Field(default=15, ge=1, le=50)


class KeptOut(Strict):
    key: str
    name: str
    distance_km: float
    score: float


class CandidatesOut(Strict):
    kept: list[KeptOut]
    dropped: dict[str, int]


def candidates_filter(
    ctx: PluginContext, inp: CandidatesInput, cfg: CandidatesConfig
) -> CandidatesOut:
    kept, dropped = pure.filter_candidates(
        [c.model_dump() for c in inp.candidates], [_named(p) for p in inp.exclude],
        (inp.center.lat, inp.center.lng), cfg.radius_km, min_rating=cfg.min_rating,
        max_rating_count=cfg.max_rating_count, limit=cfg.limit,
    )  # fmt: skip
    return CandidatesOut(
        kept=[
            KeptOut(key=k["key"], name=k["name"], distance_km=k["distance_km"], score=k["score"])
            for k in kept
        ],
        dropped=dropped,
    )


class SlotsInput(Strict):
    start_date: date | None = None
    end_date: date | None = None
    stops: list[StopIn] = Field(default_factory=list, max_length=MAX_POINTS)
    wants: list[OpeningHours | None] = Field(min_length=1, max_length=50)
    prefer_day: date | None = None


class SlotsConfig(Strict):
    duration_min: int = Field(default=pure.DEFAULT_VISIT_MIN, ge=15, le=12 * 60)


class Window(Strict):
    start: str
    end: str


class SlotOut(Strict):
    day: date | None
    window: Window | None


class SlotsOut(Strict):
    slots: list[SlotOut]


def schedule_suggest(ctx: PluginContext, inp: SlotsInput, cfg: SlotsConfig) -> SlotsOut:
    slots = pure.suggest_slots(
        inp.start_date, inp.end_date, _stops(inp.stops), [_hours(h) for h in inp.wants],
        duration_min=cfg.duration_min, prefer_day=inp.prefer_day,
    )  # fmt: skip
    return SlotsOut(slots=[SlotOut(day=d, window=Window(**w) if w else None) for d, w in slots])


def plugins() -> list[Any]:
    A = Category.analysis
    common = {"limits": SMALL, "tags": {"places"}}
    return [
        make(
            plugin_id="places.maps_url.parse",
            name="Parse a Google Maps link",
            description="Checks a Maps link against the allow-list (https, Google Maps hosts, "
            "no userinfo or IP literals) and reads the place name, coordinates (!3d/!4d over "
            "the @ viewport), place id, CID or feature id. Never fetches anything.",
            category=Category.text,
            capabilities={"geo.parse.maps_url"},
            input_model=UrlInput,
            output_model=ParsedOut,
            handler=parse_maps_link,
            tests=("test_places_maps_url_plugin",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.geo.legs",
            name="Travel legs (estimate)",
            description="Straight-line distance between consecutive points times a road "
            "factor, with a walking or driving time: an estimate (method haversine).",
            category=A,
            capabilities={"geo.distance"},
            input_model=PointsInput,
            output_model=LegsOut,
            handler=travel_legs,
            tests=("test_places_geo_plugins",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.route.order",
            name="Visit order",
            description="A short visit order: nearest neighbour from the start (or the first "
            "point), then 2-opt on the open path. Deterministic; points without coordinates "
            "go last.",
            category=A,
            capabilities={"geo.route.order"},
            input_model=PointsInput,
            output_model=OrderOut,
            handler=route_order,
            tests=("test_places_geo_plugins",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.dedupe",
            name="Duplicate places",
            description="A candidate duplicates an existing place when it is the same provider "
            "place, or has the same normalised name (case, accents and punctuation ignored) "
            "within radius_m metres.",
            category=A,
            capabilities={"geo.dedupe"},
            input_model=DedupeInput,
            config_model=DedupeConfig,
            output_model=DedupeOut,
            handler=dedupe_places,
            tests=("test_places_geo_plugins",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.trip.conflicts",
            name="Trip conflicts",
            description="Stops outside the trip's dates, overlapping times, transfers shorter "
            "than the travel estimate, stops when the place is closed, and days planned "
            "beyond their capacity.",
            category=A,
            capabilities={"trip.conflicts"},
            input_model=ConflictsInput,
            config_model=ConflictsConfig,
            output_model=ConflictsOut,
            handler=trip_conflicts,
            tests=("test_places_trip_plugins",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.hours.check",
            name="Opening hours check",
            description="Whether a place is open for a visit (day, time, duration) from its "
            "periods (day 0 = Sunday); null when the hours are unknown.",
            category=A,
            capabilities={"geo.hours.check"},
            input_model=HoursInput,
            output_model=HoursOut,
            handler=hours_check,
            tests=("test_places_trip_plugins",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.candidates.filter",
            name="Filter place candidates",
            description="Drops candidates that are too far, already saved or in the trip, "
            "permanently closed or outside the rating filters, then scores the rest by "
            "rating and closeness.",
            category=A,
            capabilities={"trip.candidates.filter"},
            input_model=CandidatesInput,
            config_model=CandidatesConfig,
            output_model=CandidatesOut,
            handler=candidates_filter,
            tests=("test_places_trip_plugins",),
            **common,  # type: ignore[arg-type]
        ),
        make(
            plugin_id="places.schedule.suggest",
            name="Suggest days and time windows",
            description="A day and time window per wanted visit, only inside the trip's dates "
            "and only in free time while the place is open; null when nothing fits.",
            category=A,
            capabilities={"trip.schedule.suggest"},
            input_model=SlotsInput,
            config_model=SlotsConfig,
            output_model=SlotsOut,
            handler=schedule_suggest,
            tests=("test_places_trip_plugins",),
            **common,  # type: ignore[arg-type]
        ),
    ]
