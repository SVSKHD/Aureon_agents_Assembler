"""Places to Visit and trips API shapes (docs/50-places.md; the contract is the app's
docs/places-api.md). Inputs forbid unknown fields and cap every size. Schema names are
prefixed (Place*, Trip*, Stop*, Suggestion*) so they never collide in the OpenAPI document."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

PlaceCategory = Literal[
    "temple", "restaurant", "cafe", "attraction", "museum", "park", "beach", "viewpoint",
    "nature", "resort", "hotel", "shopping", "nightlife", "historic", "religious", "other",
]  # fmt: skip
PlaceProvider = Literal["google", "osm", "manual"]
PhotoSource = Literal["google", "commons", "upload"]
TripStatus = Literal["planned", "active", "completed", "archived"]
StopStatus = Literal["planned", "visited", "skipped"]
RunStatus = Literal["running", "succeeded", "failed", "cancelled"]
SuggestAction = Literal[
    "missed_places", "nearby", "hidden_gems", "temples", "food", "family", "review_itinerary",
    "optimize_order", "closed_alternatives", "conflicts", "fill_days", "custom",
]  # fmt: skip
ModelTier = Literal["fast", "capable"]
ConflictKind = Literal["overlap", "outside_trip", "closed", "overfull_day", "tight_transfer"]
BulkAction = Literal[
    "archive", "unarchive", "delete", "favorite", "unfavorite", "pin", "unpin",
    "add_to_collection", "remove_from_collection",
]  # fmt: skip
PlaceSort = Literal["recent", "name", "rating", "visited"]

ClientId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ShortName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Clock = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
DocId = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Lat = Annotated[float, Field(ge=-90, le=90)]
Lng = Annotated[float, Field(ge=-180, le=180)]


def _maps_link(v: str) -> str:
    from app.places.pure import LinkError, check_maps_url

    try:
        return check_maps_url(v).url
    except LinkError as exc:
        raise ValueError(exc.message) from None


def _web_link(v: str) -> str:
    if not v.lower().startswith(("https://", "http://")) or any(c.isspace() for c in v):
        raise ValueError("a web link must start with https:// or http://")
    return v


Url = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=2048), AfterValidator(_maps_link)
]
WebUrl = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=1000), AfterValidator(_web_link)
]


def _unique[T](values: list[T]) -> list[T]:
    return list(dict.fromkeys(values))


def _zone(v: str) -> str:
    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown timezone {v!r}") from None
    return v


Timezone = Annotated[str, StringConstraints(min_length=1, max_length=64), AfterValidator(_zone)]
IdList = Annotated[
    list[Annotated[str, StringConstraints(min_length=1, max_length=256)]],
    Field(max_length=200),
    AfterValidator(_unique),
]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- shared pieces ---------------------------------------------------------------------------


class PhotoAttribution(BaseModel):
    text: str
    author: str | None = None
    author_url: str | None = None
    license: str | None = None
    license_url: str | None = None


class PhotoRef(BaseModel):
    key: str
    source: PhotoSource
    width: int | None = None
    height: int | None = None
    attribution: PhotoAttribution


class PhotoPreview(PhotoRef):
    url: str | None = Field(default=None, description="temporary; never store it")


class PlaceDayTime(BaseModel):
    day: int = Field(ge=0, le=6, description="0 = Sunday (Google's convention)")
    time: Clock


class PlacePeriod(BaseModel):
    open: PlaceDayTime
    close: PlaceDayTime | None = None


class PlaceOpeningHours(BaseModel):
    weekday_text: list[str] = Field(default_factory=list, max_length=14)
    periods: list[PlacePeriod] = Field(default_factory=list, max_length=50)


class PlaceLatLng(_In):
    lat: Lat
    lng: Lng


class TripLocation(_In):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    lat: Lat
    lng: Lng


# --- places ----------------------------------------------------------------------------------


class PlaceOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    name: str
    category: PlaceCategory
    categories: list[str]
    address: str | None
    lat: float | None
    lng: float | None
    maps_url: str | None
    canonical_url: str | None
    provider: PlaceProvider
    provider_place_id: str | None
    photos: list[PhotoRef]
    rating: float | None
    rating_count: int | None
    opening_hours: PlaceOpeningHours | None
    website: str | None
    phone: str | None
    attribution: str | None
    refreshed_at: datetime | None
    provider_stale: bool
    notes: str
    favorite: bool
    pinned: bool
    archived: bool
    visited: bool
    last_visited_on: date | None
    visit_count: int
    collection_ids: list[uuid.UUID]
    note_ids: list[str]
    trip_ids: list[uuid.UUID]
    version: int
    created_at: datetime
    updated_at: datetime


class PlacePreview(BaseModel):
    provider: PlaceProvider
    provider_place_id: str | None
    name: str
    category: PlaceCategory
    categories: list[str]
    address: str | None
    lat: float | None
    lng: float | None
    maps_url: str | None
    canonical_url: str | None
    photos: list[PhotoPreview]
    rating: float | None
    rating_count: int | None
    opening_hours: PlaceOpeningHours | None
    website: str | None
    phone: str | None
    attribution: str | None
    duplicate_of: uuid.UUID | None
    confidence: Literal["exact", "nearby", "parsed"]


class PlacePreviewIn(_In):
    """A preview as resolve/search answered it, sent back to save it. The server prefers its
    own copy (kept for an hour after the lookup); this one is used, sanitised, otherwise."""

    provider: Literal["google", "osm"]
    provider_place_id: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    name: Name
    category: PlaceCategory = "other"
    categories: Annotated[list[Annotated[str, StringConstraints(max_length=80)]],
                          Field(max_length=30)] = []  # fmt: skip
    address: Annotated[str, StringConstraints(max_length=500)] | None = None
    lat: Lat | None = None
    lng: Lng | None = None
    maps_url: Url | None = None
    canonical_url: Url | None = None
    photos: Annotated[list[dict[str, Any]], Field(max_length=10)] = []
    rating: Annotated[float, Field(ge=0, le=5)] | None = None
    rating_count: Annotated[int, Field(ge=0)] | None = None
    opening_hours: PlaceOpeningHours | None = None
    website: WebUrl | None = None
    phone: Annotated[str, StringConstraints(max_length=64)] | None = None
    attribution: Annotated[str, StringConstraints(max_length=200)] | None = None
    duplicate_of: uuid.UUID | None = None
    confidence: Literal["exact", "nearby", "parsed"] | None = None


class PlaceManualIn(_In):
    name: Name
    category: PlaceCategory = "other"
    categories: Annotated[list[Annotated[str, StringConstraints(max_length=80)]],
                          Field(max_length=30)] = []  # fmt: skip
    address: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    lat: Lat | None = None
    lng: Lng | None = None
    maps_url: Url | None = None
    website: WebUrl | None = None
    phone: Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)] | None = None

    @model_validator(mode="after")
    def _both(self) -> PlaceManualIn:
        if (self.lat is None) != (self.lng is None):
            raise ValueError("send both lat and lng, or neither")
        return self


class PlaceCreateIn(_In):
    client_id: ClientId
    preview: PlacePreviewIn | None = None
    manual: PlaceManualIn | None = None
    notes: Annotated[str, StringConstraints(max_length=20_000)] = ""
    favorite: bool = False
    collection_ids: Annotated[list[uuid.UUID], Field(max_length=50), AfterValidator(_unique)] = []

    @model_validator(mode="after")
    def _one(self) -> PlaceCreateIn:
        if (self.preview is None) == (self.manual is None):
            raise ValueError("send exactly one of preview or manual")
        return self


class PlacePatchIn(_In):
    version: int = Field(ge=1)
    name: Name | None = None
    category: PlaceCategory | None = None
    notes: Annotated[str, StringConstraints(max_length=20_000)] | None = None
    favorite: bool | None = None
    pinned: bool | None = None
    archived: bool | None = None
    note_ids: IdList | None = None


class PlaceResolveIn(_In):
    url: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class PlaceResolveOut(BaseModel):
    preview: PlacePreview
    provider: str


class PlaceSearchIn(_In):
    q: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]
    near: PlaceLatLng | None = None
    radius_km: Annotated[float, Field(gt=0, le=50)] = 10
    limit: Annotated[int, Field(ge=1, le=20)] = 10


class PlaceSearchOut(BaseModel):
    items: list[PlacePreview]
    provider: str


class PlaceVisitIn(_In):
    visited_on: date
    trip_id: uuid.UUID | None = None


class PlaceBulkIn(_In):
    ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=500), AfterValidator(_unique)]
    action: BulkAction
    collection_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _collection(self) -> PlaceBulkIn:
        needs = self.action in ("add_to_collection", "remove_from_collection")
        if needs and self.collection_id is None:
            raise ValueError(f"{self.action} needs collection_id")
        return self


class PlaceBulkOut(BaseModel):
    updated: int


class PlaceProvidersGoogle(BaseModel):
    configured: bool
    routes_enabled: bool


class PlaceProvidersOsm(BaseModel):
    enabled: bool


class PlaceProvidersOut(BaseModel):
    google: PlaceProvidersGoogle
    osm: PlaceProvidersOsm
    attribution: dict[str, str]


# --- collections -------------------------------------------------------------------------------


class PlaceCollectionOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    name: str
    icon: str | None
    cover_place_id: uuid.UUID | None
    position: int
    place_count: int
    version: int
    created_at: datetime
    updated_at: datetime


class PlaceCollectionIn(_In):
    client_id: ClientId
    name: ShortName
    icon: Annotated[str, StringConstraints(max_length=64)] | None = None
    cover_place_id: uuid.UUID | None = None
    position: Annotated[int, Field(ge=0, le=100_000)] | None = None


class PlaceCollectionPatch(_In):
    version: int = Field(ge=1)
    name: ShortName | None = None
    icon: Annotated[str, StringConstraints(max_length=64)] | None = None
    cover_place_id: uuid.UUID | None = None
    position: Annotated[int, Field(ge=0, le=100_000)] | None = None


# --- trips -------------------------------------------------------------------------------------


class TripOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    name: str
    description: str
    notes: str
    destinations: list[str]
    start_date: date | None
    end_date: date | None
    timezone: str
    start_location: dict[str, Any] | None
    cover_place_id: uuid.UUID | None
    status: TripStatus
    completed_at: datetime | None
    note_ids: list[str]
    task_ids: list[str]
    stop_count: int
    visited_count: int
    version: int
    created_at: datetime
    updated_at: datetime


Destinations = Annotated[
    list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]],
    Field(max_length=30),
    AfterValidator(_unique),
]


class _TripFields(_In):
    description: Annotated[str, StringConstraints(max_length=4000)] | None = None
    notes: Annotated[str, StringConstraints(max_length=50_000)] | None = None
    destinations: Destinations | None = None
    start_date: date | None = None
    end_date: date | None = None
    timezone: Timezone | None = None
    start_location: TripLocation | None = None
    cover_place_id: uuid.UUID | None = None
    status: TripStatus | None = None
    note_ids: IdList | None = None
    task_ids: IdList | None = None

    @field_validator("start_date", "end_date")
    @classmethod
    def _years(cls, v: date | None) -> date | None:
        if v is not None and not 1900 <= v.year <= 2200:
            raise ValueError("date out of range")
        return v


class TripIn(_TripFields):
    client_id: ClientId
    name: Name

    @model_validator(mode="after")
    def _dates(self) -> TripIn:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date is before start_date")
        return self


class TripPatch(_TripFields):
    version: int = Field(ge=1)
    name: Name | None = None


class StopOut(BaseModel):
    id: uuid.UUID
    client_id: str | None
    trip_id: uuid.UUID
    place_id: uuid.UUID
    day: date | None
    position: int
    time: str | None
    duration_min: int | None
    status: StopStatus
    note: str
    calendar_doc_id: str | None
    reminder_doc_id: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class TripConflict(BaseModel):
    kind: ConflictKind
    stop_ids: list[uuid.UUID]
    day: date | None
    message: str


class TripDetail(TripOut):
    stops: list[StopOut]
    places: list[PlaceOut]
    conflicts: list[TripConflict]


class TripDuplicateIn(_In):
    client_id: ClientId
    name: Name
    start_date: date | None = None


class StopIn(_In):
    client_id: ClientId
    place_id: uuid.UUID | None = None
    preview: PlacePreviewIn | None = None
    day: date | None = None
    time: Clock | None = None
    duration_min: Annotated[int, Field(ge=0, le=1440)] | None = None
    note: Annotated[str, StringConstraints(max_length=2000)] = ""

    @model_validator(mode="after")
    def _one(self) -> StopIn:
        if (self.place_id is None) == (self.preview is None):
            raise ValueError("send exactly one of place_id or preview")
        return self


class StopPatch(_In):
    version: int = Field(ge=1)
    day: date | None = None
    time: Clock | None = None
    duration_min: Annotated[int, Field(ge=0, le=1440)] | None = None
    status: StopStatus | None = None
    note: Annotated[str, StringConstraints(max_length=2000)] | None = None
    calendar_doc_id: DocId | None = None
    reminder_doc_id: DocId | None = None


class ScheduleStop(_In):
    id: uuid.UUID
    day: date | None
    position: Annotated[int, Field(ge=0, le=10_000)]
    time: Clock | None = None
    duration_min: Annotated[int, Field(ge=0, le=1440)] | None = None
    status: StopStatus | None = None


class TripScheduleIn(_In):
    version: int = Field(ge=1)
    stops: Annotated[list[ScheduleStop], Field(max_length=500)]

    @model_validator(mode="after")
    def _unique_ids(self) -> TripScheduleIn:
        ids = [s.id for s in self.stops]
        if len(set(ids)) != len(ids):
            raise ValueError("each stop at most once")
        return self


class TripLeg(BaseModel):
    from_stop: uuid.UUID
    to_stop: uuid.UUID
    day: date | None
    distance_km: float
    travel_min: int
    estimate: bool
    method: Literal["haversine", "google_routes"]


class TripRouteOut(BaseModel):
    legs: list[TripLeg]
    order_suggestion: list[uuid.UUID]


# --- Trip Assistant ----------------------------------------------------------------------------


class TripAiActions(BaseModel):
    missed_places: bool = False
    nearby: bool = False
    hidden_gems: bool = False
    temples: bool = False
    food: bool = False
    family: bool = False
    review_itinerary: bool = False
    optimize_order: bool = False
    closed_alternatives: bool = False
    conflicts: bool = False
    fill_days: bool = False
    custom: bool = False


class TripAiActionsPatch(_In):
    missed_places: bool | None = None
    nearby: bool | None = None
    hidden_gems: bool | None = None
    temples: bool | None = None
    food: bool | None = None
    family: bool | None = None
    review_itinerary: bool | None = None
    optimize_order: bool | None = None
    closed_alternatives: bool | None = None
    conflicts: bool | None = None
    fill_days: bool | None = None
    custom: bool | None = None


class TripAiBudget(BaseModel):
    spent_usd: float
    limit_usd: float


class TripAiPreferencesOut(BaseModel):
    enabled_globally: bool
    consent: bool
    consented_at: datetime | None
    actions: TripAiActions
    model: ModelTier
    models: dict[str, str | None]
    budget: TripAiBudget


class TripAiPreferencesIn(_In):
    consent: bool | None = None
    actions: TripAiActionsPatch | None = None
    model: ModelTier | None = None


class SuggestIn(_In):
    client_id: ClientId
    action: SuggestAction
    instructions: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ""
    day: date | None = None
    radius_km: Annotated[float, Field(gt=0, le=50)] = 15
    model: ModelTier | None = None


class SuggestionWindow(BaseModel):
    start: str
    end: str


class Suggestion(BaseModel):
    key: str
    verified: bool
    preview: PlacePreview
    reason: str
    relevance: float | None
    suggested_day: date | None
    suggested_window: SuggestionWindow | None
    distance_km: float | None
    travel_min: int | None
    estimate: bool
    accepted_stop_id: uuid.UUID | None


class SuggestionStep(BaseModel):
    key: str
    kind: Literal["python", "ai", "provider"]
    status: Literal["succeeded", "failed", "skipped", "cancelled"]
    duration_ms: int
    note: str


class SuggestionUnverified(BaseModel):
    name: str
    reason: str


class SuggestionOrder(BaseModel):
    day: date | None
    stop_ids: list[uuid.UUID]


class SuggestionRunOut(BaseModel):
    id: uuid.UUID
    client_id: str
    trip_id: uuid.UUID
    action: SuggestAction
    instructions: str
    status: RunStatus
    ai_used: bool
    ai_reason: str | None
    ai_required: bool
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    duration_ms: int
    error: str | None
    correlation_id: uuid.UUID
    run_id: uuid.UUID | None
    steps: list[SuggestionStep]
    review: str | None
    suggestions: list[Suggestion]
    unverified: list[SuggestionUnverified]
    conflicts: list[TripConflict]
    order: list[SuggestionOrder]
    created_at: datetime
    finished_at: datetime | None


class AcceptItem(_In):
    key: Annotated[str, StringConstraints(min_length=1, max_length=16)]
    day: date | None = None
    time: Clock | None = None


class SuggestionAcceptIn(_In):
    items: Annotated[list[AcceptItem], Field(min_length=1, max_length=20)]

    @model_validator(mode="after")
    def _unique_keys(self) -> SuggestionAcceptIn:
        keys = [i.key for i in self.items]
        if len(set(keys)) != len(keys):
            raise ValueError("each suggestion at most once")
        return self


# --- export, delete-all ------------------------------------------------------------------------

DELETE_PHRASE = "delete all my places"


class PlacesDeleteDataIn(_In):
    confirm: str


class PlacesDeleteDataOut(BaseModel):
    deleted: dict[str, int]
