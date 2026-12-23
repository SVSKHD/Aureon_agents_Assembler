"""Places to Visit and trips (docs/50-places.md): schema `places`.

- Tables: places, collections, collection_places, place_visits, trips, trip_stops,
  suggestion_runs, ai_preferences. Every row has `user_id` → core.users ON DELETE CASCADE.
- Rows that point at another row of the same user do it by (id, user_id) composite foreign
  keys: a stop, a visit, a collection membership, a suggestion run or a cover place can never
  belong to another user's trip or place, even by SQL. Nullable links use
  ON DELETE SET NULL (<column>) so the owner column is never cleared.
- One saved place per (user, provider, provider place id): a unique index.
- ai.usage: ck_usage_budget also accepts 'places' (the Trip Assistant's budget), like 0044.
- Grants as in 0044 for schema `places`; deploy/sql/roles.sql lists `places` too.

Downgrade is refused while any places row exists (it would delete people's saved places and
trips). With none, it drops the tables and the schema and puts the old budget check back
(NOT VALID while 'places' usage rows exist, so history stays and new ones are refused).

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0050"
down_revision: str | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "places"
CK = "ck_usage_budget"
OLD_BUDGETS = "budget IN ('investments','business','chat','reserve','kratos','fitness')"
NEW_BUDGETS = "budget IN ('investments','business','chat','reserve','kratos','fitness','places')"
# Children first.
TABLES = (
    "suggestion_runs", "trip_stops", "place_visits", "collection_places", "collections",
    "trips", "places", "ai_preferences",
)  # fmt: skip

CATEGORIES = (
    "category IN ('temple', 'restaurant', 'cafe', 'attraction', 'museum', 'park', 'beach', "
    "'viewpoint', 'nature', 'resort', 'hotel', 'shopping', 'nightlife', 'historic', "
    "'religious', 'other')"
)
ACTIONS = (
    "action IN ('missed_places', 'nearby', 'hidden_gems', 'temples', 'food', 'family', "
    "'review_itinerary', 'optimize_order', 'closed_alternatives', 'conflicts', 'fill_days', "
    "'custom')"
)

GRANTS = """
DO $$
DECLARE
  r record;
  s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['places'] LOOP
    CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
    FOR r IN
      SELECT rolname FROM pg_roles
      WHERE rolname <> current_user AND NOT rolsuper AND rolname NOT LIKE 'pg\\_%'
        AND has_schema_privilege(oid, 'trading', 'USAGE')
    LOOP
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, r.rolname);
      IF has_table_privilege(r.rolname, 'trading.trading_signals', 'INSERT') THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
                       s, r.rolname);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'GRANT USAGE, SELECT ON SEQUENCES TO %I', s, r.rolname);
      ELSIF has_table_privilege(r.rolname, 'trading.trading_signals', 'SELECT') THEN
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I', s, r.rolname);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO %I',
                       s, r.rolname);
      END IF;
    END LOOP;
  END LOOP;
END
$$;
"""


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS places")
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    op.create_check_constraint(op.f(CK), "usage", NEW_BUDGETS, schema="ai")
    op.create_table(
        "ai_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("consent", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "actions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("model_tier", sa.String(length=8), server_default="fast", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "model_tier IN ('fast', 'capable')", name=op.f("ck_ai_preferences_model_tier")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_ai_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_ai_preferences")),
        schema=S,
    )
    op.create_table(
        "places",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("category", sa.String(length=16), server_default="other", nullable=False),
        sa.Column(
            "categories",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("address", sa.String(length=500), nullable=True),
        sa.Column("lat", sa.Double(), nullable=True),
        sa.Column("lng", sa.Double(), nullable=True),
        sa.Column("maps_url", sa.String(length=2048), nullable=True),
        sa.Column("canonical_url", sa.String(length=2048), nullable=True),
        sa.Column("provider", sa.String(length=8), server_default="manual", nullable=False),
        sa.Column("provider_place_id", sa.String(length=300), nullable=True),
        sa.Column(
            "photos",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("rating", sa.Numeric(precision=2, scale=1), nullable=True),
        sa.Column("rating_count", sa.Integer(), nullable=True),
        sa.Column("opening_hours", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("website", sa.String(length=1000), nullable=True),
        sa.Column("phone", sa.String(length=64), nullable=True),
        sa.Column("attribution", sa.String(length=200), nullable=True),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_stale", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("notes", sa.Text(), server_default="", nullable=False),
        sa.Column("favorite", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("archived", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "note_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            CATEGORIES,
            name=op.f("ck_places_category"),
        ),
        sa.CheckConstraint(
            "provider = 'manual' OR provider_place_id IS NOT NULL",
            name=op.f("ck_places_provider_place_id"),
        ),
        sa.CheckConstraint(
            "provider IN ('google', 'osm', 'manual')", name=op.f("ck_places_provider")
        ),
        sa.CheckConstraint(
            "(lat IS NULL) = (lng IS NULL)", name=op.f("ck_places_lat_lng_together")
        ),
        sa.CheckConstraint("lat IS NULL OR lat BETWEEN -90 AND 90", name=op.f("ck_places_lat")),
        sa.CheckConstraint("lng IS NULL OR lng BETWEEN -180 AND 180", name=op.f("ck_places_lng")),
        sa.CheckConstraint(
            "rating IS NULL OR rating BETWEEN 0 AND 5", name=op.f("ck_places_rating")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_places_version")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["core.users.id"], name=op.f("fk_places_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_places")),
        sa.UniqueConstraint("id", "user_id", name="uq_places_id_user_id"),
        sa.UniqueConstraint("user_id", "client_id", name="uq_places_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_places_places_provider_refreshed",
        "places",
        ["provider", "refreshed_at"],
        unique=False,
        schema=S,
        postgresql_where=sa.text("provider = 'google' AND NOT provider_stale"),
    )
    op.create_index(
        "ix_places_places_user_id_updated_at",
        "places",
        ["user_id", "updated_at"],
        unique=False,
        schema=S,
    )
    op.create_index(
        "uq_places_places_user_provider_place",
        "places",
        ["user_id", "provider", "provider_place_id"],
        unique=True,
        schema=S,
        postgresql_where=sa.text("provider_place_id IS NOT NULL"),
    )
    op.create_table(
        "collections",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("icon", sa.String(length=64), nullable=True),
        sa.Column("cover_place_id", sa.Uuid(), nullable=True),
        sa.Column("position", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_collections_version")),
        sa.ForeignKeyConstraint(
            ["cover_place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            name="fk_collections_cover_place_id_user_id_places",
            ondelete="SET NULL (cover_place_id)",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_collections_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_collections")),
        sa.UniqueConstraint("id", "user_id", name="uq_collections_id_user_id"),
        sa.UniqueConstraint("user_id", "client_id", name="uq_collections_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_places_collections_user_id_position",
        "collections",
        ["user_id", "position"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "trips",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.String(length=4000), server_default="", nullable=False),
        sa.Column("notes", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "destinations",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("timezone", sa.String(length=64), server_default="UTC", nullable=False),
        sa.Column("start_location", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("cover_place_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=10), server_default="planned", nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "note_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "task_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'active', 'completed', 'archived')", name=op.f("ck_trips_status")
        ),
        sa.CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR end_date >= start_date",
            name=op.f("ck_trips_dates"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_trips_version")),
        sa.ForeignKeyConstraint(
            ["cover_place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            name="fk_trips_cover_place_id_user_id_places",
            ondelete="SET NULL (cover_place_id)",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["core.users.id"], name=op.f("fk_trips_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trips")),
        sa.UniqueConstraint("id", "user_id", name="uq_trips_id_user_id"),
        sa.UniqueConstraint("user_id", "client_id", name="uq_trips_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_places_trips_user_id_start_date",
        "trips",
        ["user_id", "start_date"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "collection_places",
        sa.Column("collection_id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["collection_id", "user_id"],
            ["places.collections.id", "places.collections.user_id"],
            name="fk_collection_places_collection_id_user_id_collections",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            name="fk_collection_places_place_id_user_id_places",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_collection_places_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("collection_id", "place_id", name=op.f("pk_collection_places")),
        schema=S,
    )
    op.create_index(
        "ix_places_collection_places_place_id",
        "collection_places",
        ["place_id"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "place_visits",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.Uuid(), nullable=False),
        sa.Column("visited_on", sa.Date(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            name="fk_place_visits_place_id_user_id_places",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trip_id", "user_id"],
            ["places.trips.id", "places.trips.user_id"],
            name="fk_place_visits_trip_id_user_id_trips",
            ondelete="SET NULL (trip_id)",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_place_visits_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_place_visits")),
        sa.UniqueConstraint("place_id", "visited_on", name="uq_place_visits_place_id_visited_on"),
        schema=S,
    )
    op.create_index(
        "ix_places_place_visits_user_id_visited_on",
        "place_visits",
        ["user_id", "visited_on"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "suggestion_runs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=24), nullable=False),
        sa.Column("instructions", sa.String(length=2000), server_default="", nullable=False),
        sa.Column("status", sa.String(length=10), server_default="running", nullable=False),
        sa.Column("ai_used", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("ai_required", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("ai_reason", sa.String(length=200), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("duration_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.String(length=64), nullable=True),
        sa.Column("correlation_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "usage_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "steps",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("review", sa.Text(), nullable=True),
        sa.Column(
            "suggestions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "unverified",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "conflicts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "order",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "request",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            ACTIONS,
            name=op.f("ck_suggestion_runs_action"),
        ),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_suggestion_runs_status"),
        ),
        sa.ForeignKeyConstraint(
            ["trip_id", "user_id"],
            ["places.trips.id", "places.trips.user_id"],
            name="fk_suggestion_runs_trip_id_user_id_trips",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_suggestion_runs_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_suggestion_runs")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_suggestion_runs_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_places_suggestion_runs_status_created_at",
        "suggestion_runs",
        ["status", "created_at"],
        unique=False,
        schema=S,
    )
    op.create_index(
        "ix_places_suggestion_runs_trip_id_created_at",
        "suggestion_runs",
        ["trip_id", "created_at"],
        unique=False,
        schema=S,
    )
    op.create_table(
        "trip_stops",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=True),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=True),
        sa.Column("position", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("time", sa.Time(), nullable=True),
        sa.Column("duration_min", sa.SmallInteger(), nullable=True),
        sa.Column("status", sa.String(length=8), server_default="planned", nullable=False),
        sa.Column("note", sa.String(length=2000), server_default="", nullable=False),
        sa.Column("calendar_doc_id", sa.String(length=256), nullable=True),
        sa.Column("reminder_doc_id", sa.String(length=256), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'visited', 'skipped')", name=op.f("ck_trip_stops_status")
        ),
        sa.CheckConstraint(
            "duration_min IS NULL OR duration_min BETWEEN 0 AND 1440",
            name=op.f("ck_trip_stops_duration_min"),
        ),
        sa.CheckConstraint("position >= 0", name=op.f("ck_trip_stops_position")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_trip_stops_version")),
        sa.ForeignKeyConstraint(
            ["place_id", "user_id"],
            ["places.places.id", "places.places.user_id"],
            name="fk_trip_stops_place_id_user_id_places",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trip_id", "user_id"],
            ["places.trips.id", "places.trips.user_id"],
            name="fk_trip_stops_trip_id_user_id_trips",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["core.users.id"],
            name=op.f("fk_trip_stops_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_stops")),
        sa.UniqueConstraint("user_id", "client_id", name="uq_trip_stops_user_id_client_id"),
        schema=S,
    )
    op.create_index(
        "ix_places_trip_stops_place_id", "trip_stops", ["place_id"], unique=False, schema=S
    )
    op.create_index(
        "ix_places_trip_stops_trip_id_day_position",
        "trip_stops",
        ["trip_id", "day", "position"],
        unique=False,
        schema=S,
    )
    op.execute(GRANTS)


def downgrade() -> None:
    bind = op.get_bind()
    counts = {
        t: bind.scalar(sa.text(f"SELECT count(*) FROM places.{t}"))  # noqa: S608 (fixed names)
        for t in TABLES
    }
    held = {t: n for t, n in counts.items() if n}
    if held:
        listed = ", ".join(f"{n} in {t}" for t, n in held.items())
        raise RuntimeError(
            f"refusing to downgrade: places data exists ({listed}); export it "
            "(GET /api/v1/places/export) or delete it (DELETE /api/v1/places/data) first"
        )
    for t in TABLES:
        op.drop_table(t, schema=S)
    op.execute("DROP SCHEMA IF EXISTS places")
    places_usage = bind.scalar(sa.text("SELECT count(*) FROM ai.usage WHERE budget = 'places'"))
    op.drop_constraint(op.f(CK), "usage", schema="ai", type_="check")
    op.execute(f"ALTER TABLE ai.usage ADD CONSTRAINT {CK} CHECK ({OLD_BUDGETS}) NOT VALID")
    if not places_usage:
        op.execute(f"ALTER TABLE ai.usage VALIDATE CONSTRAINT {CK}")
