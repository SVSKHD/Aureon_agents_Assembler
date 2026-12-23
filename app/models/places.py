"""Places to Visit and trips, schema `places` (docs/50-places.md, migration 0045).

Every row belongs to one user (`user_id` → core.users ON DELETE CASCADE); the API scopes every
query by it and answers 404 for another account's row, admins included. Rows that point at
another row of the same user do it by (id, user_id) composite foreign keys, so a stop, a visit,
a collection membership or a suggestion run can never reference another user's row, even in SQL.

- places               saved places (Google / OSM / manual). Google content other than the
                       place id is cached at most 30 days (`refreshed_at`, `provider_stale`).
- collections          the person's lists of places
- collection_places    membership (collection, place)
- place_visits         visit history (one row per place and day)
- trips                trips with dates, timezone, destinations, linked workspace ids
- trip_stops           a place in a trip: day (null = unscheduled), position, time, duration
- suggestion_runs      Trip Assistant runs: steps, model, tokens/cost (null = unknown),
                       suggestions (JSON), linked to an orch.tasks row for the Observatory
- ai_preferences       consent, per-action switches and the model tier
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

S = "places"
USERS = "core.users.id"

CATEGORIES = (
    "temple", "restaurant", "cafe", "attraction", "museum", "park", "beach", "viewpoint",
    "nature", "resort", "hotel", "shopping", "nightlife", "historic", "religious", "other",
)  # fmt: skip
PROVIDERS = ("google", "osm", "manual")
TRIP_STATUSES = ("planned", "active", "completed", "archived")
STOP_STATUSES = ("planned", "visited", "skipped")
RUN_STATUSES = ("running", "succeeded", "failed", "cancelled")
ACTIONS = (
    "missed_places", "nearby", "hidden_gems", "temples", "food", "family", "review_itinerary",
    "optimize_order", "closed_alternatives", "conflicts", "fill_days", "custom",
)  # fmt: skip
MODEL_TIERS = ("fast", "capable")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def _ts(**kw: Any) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), **kw)


def _owner() -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey(USERS, ondelete="CASCADE"))


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))


def _json_list() -> Mapped[list[Any]]:
    return mapped_column(JSONB, server_default=text("'[]'::jsonb"))


class Place(Base):
    __tablename__ = "places"
    __table_args__ = (
        CheckConstraint(_in("category", CATEGORIES), name="category"),
        CheckConstraint(_in("provider", PROVIDERS), name="provider"),
        CheckConstraint("lat IS NULL OR lat BETWEEN -90 AND 90", name="lat"),
        CheckConstraint("lng IS NULL OR lng BETWEEN -180 AND 180", name="lng"),
        CheckConstraint("(lat IS NULL) = (lng IS NULL)", name="lat_lng_together"),
        CheckConstraint("rating IS NULL OR rating BETWEEN 0 AND 5", name="rating"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint(
            "provider = 'manual' OR provider_place_id IS NOT NULL", name="provider_place_id"
        ),
        UniqueConstraint("id", "user_id", name="uq_places_id_user_id"),
        UniqueConstraint("user_id", "client_id", name="uq_places_user_id_client_id"),
        # One saved place per provider place per account.
        Index(
            "uq_places_places_user_provider_place",
            "user_id",
            "provider",
            "provider_place_id",
            unique=True,
            postgresql_where=text("provider_place_id IS NOT NULL"),
        ),
        Index("ix_places_places_user_id_updated_at", "user_id", "updated_at"),
        Index(
            "ix_places_places_provider_refreshed",
            "provider",
            "refreshed_at",
            postgresql_where=text("provider = 'google' AND NOT provider_stale"),
        ),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(16), server_default="other")
    categories: Mapped[list[str]] = _json_list()
    address: Mapped[str | None] = mapped_column(String(500))
    lat: Mapped[float | None] = mapped_column(Double)
    lng: Mapped[float | None] = mapped_column(Double)
    maps_url: Mapped[str | None] = mapped_column(String(2048))
    canonical_url: Mapped[str | None] = mapped_column(String(2048))
    provider: Mapped[str] = mapped_column(String(8), server_default="manual")
    provider_place_id: Mapped[str | None] = mapped_column(String(300))
    # Photo metadata only: {key, source, width, height, attribution} (+ `file` for Commons).
    # Never Google photo bytes, photo resource names or photoUri.
    photos: Mapped[list[dict[str, Any]]] = _json_list()
    rating: Mapped[Decimal | None] = mapped_column(Numeric(2, 1))
    rating_count: Mapped[int | None] = mapped_column(Integer)
    opening_hours: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    website: Mapped[str | None] = mapped_column(String(1000))
    phone: Mapped[str | None] = mapped_column(String(64))
    attribution: Mapped[str | None] = mapped_column(String(200))
    # When the provider content was fetched (Google: at most 30 days, then cleared).
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_stale: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    notes: Mapped[str] = mapped_column(Text, server_default="")
    favorite: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    pinned: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    archived: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    note_ids: Mapped[list[str]] = _json_list()
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class PlaceCollection(Base):
    __tablename__ = "collections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["cover_place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            ondelete="SET NULL (cover_place_id)",
            name="fk_collections_cover_place_id_user_id_places",
        ),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("id", "user_id", name="uq_collections_id_user_id"),
        UniqueConstraint("user_id", "client_id", name="uq_collections_user_id_client_id"),
        Index("ix_places_collections_user_id_position", "user_id", "position"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    icon: Mapped[str | None] = mapped_column(String(64))
    cover_place_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    position: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class PlaceCollectionMember(Base):
    __tablename__ = "collection_places"
    __table_args__ = (
        ForeignKeyConstraint(
            ["collection_id", "user_id"],
            ["places.collections.id", "places.collections.user_id"],
            ondelete="CASCADE",
            name="fk_collection_places_collection_id_user_id_collections",
        ),
        ForeignKeyConstraint(
            ["place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            ondelete="CASCADE",
            name="fk_collection_places_place_id_user_id_places",
        ),
        Index("ix_places_collection_places_place_id", "place_id"),
        {"schema": S},
    )

    collection_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    place_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    added_at: Mapped[datetime] = _ts()


class PlaceVisit(Base):
    __tablename__ = "place_visits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            ondelete="CASCADE",
            name="fk_place_visits_place_id_user_id_places",
        ),
        ForeignKeyConstraint(
            ["trip_id", "user_id"],
            ["places.trips.id", "places.trips.user_id"],
            ondelete="SET NULL (trip_id)",
            name="fk_place_visits_trip_id_user_id_trips",
        ),
        UniqueConstraint("place_id", "visited_on", name="uq_place_visits_place_id_visited_on"),
        Index("ix_places_place_visits_user_id_visited_on", "user_id", "visited_on"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    place_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    visited_on: Mapped[date] = mapped_column(Date)
    trip_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = _ts()


class Trip(Base):
    __tablename__ = "trips"
    __table_args__ = (
        ForeignKeyConstraint(
            ["cover_place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            ondelete="SET NULL (cover_place_id)",
            name="fk_trips_cover_place_id_user_id_places",
        ),
        CheckConstraint(_in("status", TRIP_STATUSES), name="status"),
        CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR end_date >= start_date", name="dates"
        ),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("id", "user_id", name="uq_trips_id_user_id"),
        UniqueConstraint("user_id", "client_id", name="uq_trips_user_id_client_id"),
        Index("ix_places_trips_user_id_start_date", "user_id", "start_date"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(String(4000), server_default="")
    notes: Mapped[str] = mapped_column(Text, server_default="")
    destinations: Mapped[list[str]] = _json_list()
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    timezone: Mapped[str] = mapped_column(String(64), server_default="UTC")
    start_location: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    cover_place_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(10), server_default="planned")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note_ids: Mapped[list[str]] = _json_list()
    task_ids: Mapped[list[str]] = _json_list()
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class TripStop(Base):
    __tablename__ = "trip_stops"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trip_id", "user_id"],
            ["places.trips.id", "places.trips.user_id"],
            ondelete="CASCADE",
            name="fk_trip_stops_trip_id_user_id_trips",
        ),
        ForeignKeyConstraint(
            ["place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            ondelete="CASCADE",
            name="fk_trip_stops_place_id_user_id_places",
        ),
        CheckConstraint(_in("status", STOP_STATUSES), name="status"),
        CheckConstraint("position >= 0", name="position"),
        CheckConstraint(
            "duration_min IS NULL OR duration_min BETWEEN 0 AND 1440", name="duration_min"
        ),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("user_id", "client_id", name="uq_trip_stops_user_id_client_id"),
        Index("ix_places_trip_stops_trip_id_day_position", "trip_id", "day", "position"),
        Index("ix_places_trip_stops_place_id", "place_id"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    client_id: Mapped[str | None] = mapped_column(String(64))
    trip_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    place_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    day: Mapped[date | None] = mapped_column(Date)
    position: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    time: Mapped[time | None] = mapped_column(Time)
    duration_min: Mapped[int | None] = mapped_column(SmallInteger)
    status: Mapped[str] = mapped_column(String(8), server_default="planned")
    note: Mapped[str] = mapped_column(String(2000), server_default="")
    calendar_doc_id: Mapped[str | None] = mapped_column(String(256))
    reminder_doc_id: Mapped[str | None] = mapped_column(String(256))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class SuggestionRun(Base):
    __tablename__ = "suggestion_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trip_id", "user_id"],
            ["places.trips.id", "places.trips.user_id"],
            ondelete="CASCADE",
            name="fk_suggestion_runs_trip_id_user_id_trips",
        ),
        CheckConstraint(_in("status", RUN_STATUSES), name="status"),
        CheckConstraint(_in("action", ACTIONS), name="action"),
        UniqueConstraint("user_id", "client_id", name="uq_suggestion_runs_user_id_client_id"),
        Index("ix_places_suggestion_runs_trip_id_created_at", "trip_id", "created_at"),
        Index("ix_places_suggestion_runs_status_created_at", "status", "created_at"),
        {"schema": S},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _owner()
    trip_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    client_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(24))
    instructions: Mapped[str] = mapped_column(String(2000), server_default="")
    status: Mapped[str] = mapped_column(String(10), server_default="running")
    ai_used: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    ai_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    ai_reason: Mapped[str | None] = mapped_column(String(200))
    model: Mapped[str | None] = mapped_column(String(64))
    # null = unknown (never a silent 0)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    duration_ms: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(String(64))
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # orch.tasks.id of the Observatory run (no FK: the run may be pruned independently).
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    usage_ids: Mapped[list[int]] = _json_list()
    steps: Mapped[list[dict[str, Any]]] = _json_list()
    review: Mapped[str | None] = mapped_column(Text)
    suggestions: Mapped[list[dict[str, Any]]] = _json_list()
    unverified: Mapped[list[dict[str, Any]]] = _json_list()
    conflicts: Mapped[list[dict[str, Any]]] = _json_list()
    order: Mapped[list[dict[str, Any]]] = _json_list()
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _ts()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlacesAiPreferences(Base):
    __tablename__ = "ai_preferences"
    __table_args__ = (
        CheckConstraint(_in("model_tier", MODEL_TIERS), name="model_tier"),
        {"schema": S},
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(USERS, ondelete="CASCADE"), primary_key=True
    )
    consent: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {action: bool}; a missing action is off.
    actions: Mapped[dict[str, bool]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    model_tier: Mapped[str] = mapped_column(String(8), server_default="fast")
    updated_at: Mapped[datetime] = _ts()


# Every places table, children first: the order DELETE /places/data and the export use.
ALL_TABLES: tuple[type[Base], ...] = (
    SuggestionRun,
    TripStop,
    PlaceVisit,
    PlaceCollectionMember,
    PlaceCollection,
    Trip,
    Place,
    PlacesAiPreferences,
)
