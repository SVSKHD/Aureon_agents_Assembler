# 50 — Places to Visit, trips and the Trip Assistant

The backend of Spasta's Places to Visit (Timeline → Places): saved places from Google Maps
links, search or by hand, collections, visit history, trips with an ordered day-by-day plan,
deterministic routes and conflicts, and an optional Trip Assistant on Claude whose suggestions
are verified against a map provider and applied only when accepted.

- **Contract** (authoritative for paths, fields and error codes): the app repository's
  `docs/places-api.md`. This page documents the implementation and every place it differs
  ([Deviations](#deviations-from-the-contract)).
- **Providers** (Google Places API (New), OpenStreetMap, Wikimedia Commons): rules, field
  masks, caching and costs in [places/providers.md](places/providers.md).
- Code: `app/api/v1/places.py`, `app/api/v1/trips.py`, `app/services/places.py`,
  `app/schemas/places.py`, `app/models/places.py`, `app/places/` (`pure.py` deterministic
  logic, `links.py` short links, `providers.py` adapters, `assistant.py` the Trip Assistant),
  `app/core/safe_http.py` (SSRF-safe HTTPS, shared with Music), `app/plugins/library/places.py`
  (the pure logic as built-in plugins), migration `alembic/versions/20261224_0050_places.py`.

## Rules

- Session cookie on every route; CSRF (`x-csrf-token`) on every write.
- Every row belongs to one user. Another account's id answers **404**, exactly like a missing
  one, **admins included**. Every query filters on the caller, and rows that point at another
  row of the same user do it through `(id, user_id)` composite foreign keys, so a stop, visit,
  membership, cover place or suggestion run can never reference another user's row, even in SQL.
- Errors: `{"detail": {"code", "message", ...}}`; FastAPI's own validation errors stay 422.
- Creates carry a `client_id` (≤ 64, `[A-Za-z0-9_.:-]`); replaying it answers **201** with the
  stored row and writes nothing. Updates carry `version`; a mismatch is 409 `stale_version`
  with `detail.version` and `detail.current` (the server row).
- Lists answer `{items, total, limit, offset}`. Dates `YYYY-MM-DD`; times `HH:MM` local to the
  trip's `timezone` (IANA, validated).
- **Nothing is invented.** `day` and `time` are null unless the person set them or accepted a
  suggestion with them; moving a stop to another day clears its time. Distances and durations
  computed here carry `estimate: true` and a `method`. Ratings, hours, phones and photos appear
  only when the provider gave them.
- **No routine route ever calls a model.** Resolve, search, refresh, photos and routes call a
  place provider only; only `POST /trips/{id}/suggest` may call Claude, and only past the gates.
- Calendar events, tasks, notes and reminders stay in the app's workspace store: only their ids
  are stored here (`calendar_doc_id`, `reminder_doc_id` on stops; `note_ids` on places and
  trips; `task_ids` on trips), exactly as the app sends them.

## Storage decision

Dedicated relational tables in schema `places` (as the contract decided): one saved place per
provider id per account (a unique index), ordered stops per day, optimistic versions, cascade
deletion with the account, queries by date. JSONB only for small, always-whole values (photo
metadata, opening hours, categories, linked workspace ids, a run's steps and suggestions).

| Table | What |
|---|---|
| `places` | saved places: provider + `provider_place_id`, name, category, address, lat/lng, links, photo metadata, rating, hours, website, phone, attribution, `refreshed_at`, `provider_stale`, notes, favorite / pinned / archived, `note_ids`, `version` |
| `collections`, `collection_places` | lists of places (position, icon, cover) and membership |
| `place_visits` | one row per place and day (`visited_on`, optional `trip_id`) |
| `trips` | name, description, notes, destinations, dates, timezone, start location, cover, status, `completed_at`, `note_ids`, `task_ids`, `version` |
| `trip_stops` | a place in a trip: `day` (null = unscheduled), `position`, `time`, `duration_min`, status, note, workspace ids, `version` |
| `suggestion_runs` | Trip Assistant runs: request, steps, model, tokens / cost (null = unknown), suggestions, unverified names, conflicts, order, `correlation_id`, `run_id` (the Observatory run) |
| `ai_preferences` | consent, per-action switches, model tier |

Every table has `user_id → core.users ON DELETE CASCADE`. Deleting a place removes its stops,
visits and memberships (the trips' versions move); deleting a trip removes its stops and runs
and clears `trip_id` on visits (`ON DELETE SET NULL (trip_id)`: the owner column is never
cleared). Migration **0050** (after 0049; renumbered from 0045 when the Phase 3 runtime took 0045-0049): schema, tables, `ai.usage.ck_usage_budget` accepts
`places`, grants as in 0044; `deploy/sql/roles.sql` lists `places` in `dml_schemas`, so re-run
it after migrating. **Downgrade refuses while any places row exists**; with none it drops the
schema and restores the old budget check (`NOT VALID` while `places` usage rows exist).
Tombstones / a `/changes` feed are not implemented (optional in the contract).

## Endpoints

### `/api/v1/places`

| Method | Path | Notes |
|---|---|---|
| GET | `/providers` | `{google: {configured, routes_enabled}, osm: {enabled}, attribution: {google, osm, commons}}` |
| POST | `/resolve` `{url}` | → `{preview, provider}`. 422 `invalid_url` / `unsupported_url` / `resolve_failed`, 400 `url_not_allowed`, 424 `provider_not_configured` / `provider_unavailable` with `detail.parsed {name, lat, lng, maps_url}`, 429 `rate_limited` (Retry-After). `PLACES_RESOLVE_PER_MINUTE` per user, shared with search |
| POST | `/search` `{q, near?, radius_km? ≤ 50, limit? ≤ 20}` | explicit search only (no type-ahead) → `{items: PlacePreview[], provider}` |
| GET | `?archived=&collection_id=&favorite=&visited=&q=&sort=recent\|name\|rating\|visited&limit=&offset=` | `recent` puts pinned places first; `visited` sorts by the last visit |
| POST | `` `{client_id, preview? \| manual?, notes?, favorite?, collection_ids?}` | 201; 409 `duplicate_place` + `place_id` (same provider place, or the same normalised name within 75 m) |
| GET / PATCH / DELETE | `/{id}` | GET refreshes a Google place older than 28 days when a key is set (best effort). PATCH `{version, name?, category?, notes?, favorite?, pinned?, archived?, note_ids?}` |
| POST | `/{id}/refresh` | re-read from the provider (the person's name, notes and links stay); 424 on provider failure |
| GET | `/{id}/photos/{key}?w=16..4800` | 302 to a fresh URL (Google `photoUri` asked now; Commons thumb); 404 unknown key; 424 when the provider cannot give one |
| POST / DELETE | `/{id}/visits` `{visited_on, trip_id?}` / `?visited_on=` | → the place (with `visit_count`, `last_visited_on`); one visit per day, a repeat is a no-op |
| POST | `/bulk` `{ids ≤ 500, action, collection_id?}` | → `{updated}` (rows that changed; ids that are not yours are ignored) |
| GET / POST | `/collections` | paged list by position; POST 201 (replay-safe) |
| PATCH / DELETE | `/collections/{id}` | PATCH needs `version`; DELETE keeps the places |
| GET | `/export` | JSON attachment of every places row of yours; `PLACES_EXPORT_PER_HOUR`; audited (`places_exported`, counts only) |
| DELETE | `/data` `{"confirm": "delete all my places"}` | → `{deleted: {table: n}}`; audited (`places_data_deleted`, counts only) |

Saving a preview: the server remembers what resolve / search answered for an hour (Redis,
per user and provider id) and saves **its own copy**; a client copy is used, sanitised, only
when that is gone (Google photos keep only their index key; Commons photos are dropped).

### `/api/v1/trips`

| Method | Path | Notes |
|---|---|---|
| GET / POST | `` | `?status=&limit=&offset=` (newest start date first, undated first); POST 201 |
| GET / PATCH / DELETE | `/{id}` | GET and PATCH answer `TripDetail` (stops by day, unscheduled last, then position; the places they use; the conflicts). PATCH needs `version`; `status: completed` stamps `completed_at` |
| POST | `/{id}/duplicate` `{client_id, name, start_date?}` | 201 `TripDetail`; with `start_date` days (and the end date) shift by the same offset, otherwise no dates and every stop unscheduled; workspace ids are not copied |
| POST | `/{id}/destinations` `{client_id, place_id? \| preview?, day?, time?, duration_min?, note?}` | 201 `Stop`, last on its day; a preview is saved, or an existing duplicate reused (never 409 here) |
| PATCH / DELETE | `/{id}/destinations/{stop_id}` | PATCH needs the stop's `version`; a new `day` moves it to the end of that day and clears its time unless `time` is sent |
| PUT | `/{id}/schedule` `{version, stops: [{id, day, position, time?, duration_min?, status?}]}` | bulk reorder / move; the trip's `version` guards the order; unknown stop ids are 404 |
| GET | `/{id}/route?day=` | `{legs: [{from_stop, to_stop, day, distance_km, travel_min, estimate: true, method}], order_suggestion}` |
| GET / PUT | `/ai/preferences` | `{enabled_globally, consent, consented_at, actions: {12 booleans}, model: fast\|capable, models: {fast, capable}, budget: {spent_usd, limit_usd}}`; PUT changes only what is sent |
| POST | `/{id}/suggest` `{client_id, action, instructions?, day?, radius_km? ≤ 50 (15), model?}` | one synchronous run → 201 `SuggestionRun` |
| POST | `/{id}/suggest/{run_ref}/cancel` | 202 `{cancel_requested, run}`; `run_ref` = the run id **or** the `client_id` sent to /suggest |
| GET | `/{id}/suggestions` | past runs, newest first (paged) |
| POST | `/{id}/suggestions/{run_id}/accept` `{items: [{key, day?, time?}] ≤ 20}` | → `TripDetail`; only the items sent, `day`/`time` only as sent; accepting twice is a no-op |

The trip's `version` changes whenever its stop list or order changes (a stop added, removed,
moved to another day, the schedule replaced, a suggestion accepted, a place deleted), not when
a stop's time, note or links change (those use the stop's own `version`).

### Routes and conflicts (Python, deterministic)

- **Legs:** consecutive stops of a day (skipped stops and stops without coordinates left out):
  straight-line distance × 1.3 (road factor), walked at 4.5 km/h up to 1 km of road, driven at
  30 km/h beyond: `estimate: true, method: "haversine"`. With `PLACES_ROUTES_ENABLED` and a key,
  each leg asks the Routes API (`method: "google_routes"`, still `estimate: true`), falling back
  to the estimate on any failure.
- **order_suggestion:** nearest neighbour from the trip's `start_location` (else the first
  stop), improved by 2-opt on the open path; ties go to the input order; stops without
  coordinates last. With `day`, that day's stops; without, every scheduled stop as one tour.
- **Conflicts** (`TripDetail.conflicts`, the `conflicts` action): `outside_trip` (a day outside
  the trip's dates), `overlap` (timed stops of a day whose [time, time + duration) intersect, or
  equal times), `tight_transfer` (the gap between consecutive timed stops is shorter than the
  travel estimate), `closed` (the place's known hours do not cover the visit; untimed: closed
  all that day), `overfull_day` (durations + estimated travel above 12 h). Unknown hours never
  produce `closed`; skipped and unscheduled stops never conflict.
- Opening-hours periods use Google's convention: **day 0 = Sunday**.

## Providers

Summary (details, field masks and costs in [places/providers.md](places/providers.md)):

- **Google** when `GOOGLE_MAPS_API_KEY` is set: Details, Text Search, Nearby Search, Photos;
  minimal field masks; the place id kept indefinitely, everything else at most 30 days
  (refreshed on read after 28 days, else cleared by the daily `places-cache-cleanup` job and
  marked `provider_stale`); photo bytes, resource names and `photoUri` never stored; "Google
  Maps" + each photo's author attribution returned.
- **OpenStreetMap** while `PLACES_OSM_ENABLED`: Nominatim (one request per second app-wide via
  Redis, identifying User-Agent, cached 7 days, no type-ahead), Overpass (one query at a time,
  ≤ 10 km, tag filters, 429 backoff, cached a day), Wikidata/Commons photos with author and
  licence; "© OpenStreetMap contributors".
- Without either, resolve answers 424 with the parsed name and coordinates.
- Short links are expanded through `app/core/safe_http.py` (factored out of Music's fetcher,
  which now uses it unchanged): Location header only, ≤ 5 hops, every hop re-validated, public
  addresses only, pinned connections, no env proxies.

## The Trip Assistant

Optional; code `app/places/assistant.py`, routes in `app/api/v1/trips.py`.

**Actions.** `optimize_order` and `conflicts` are **Python only**: no gate, no model call, ever
(`ai_used: false`, `ai_required: false`; tested with `forbid_model_calls`). Results go in the
run's `order` (`[{day, stop_ids}]`) and `conflicts`. Every other action uses the model:
`missed_places`, `nearby`, `hidden_gems` (Google: rating ≥ 4.2 with ≤ 300 ratings; nearest
first), `temples`, `food`, `family`, `closed_alternatives` (near the stops that are closed when
planned, in their category; nothing to do → no model call), `fill_days`, `custom`
(`instructions` required) and `review_itinerary`.

**Gates**, in the contract's order, all before any provider or model call:
1. `PLACES_AI_ENABLED` → 503 `places_ai_disabled`;
2. the `places` (or `claude`) agent paused by an admin → 503 `ai_unavailable`;
3. consent → 403 `consent_required`;
4. the action's switch → 403 `action_disabled`;
5. `PLACES_AI_REQUESTS_PER_MINUTE` per user → 429 `rate_limited` (Retry-After);
6. the `places` budget above 0 → 402 `budget_exceeded` (the gateway also reserves against it).

Then Claude configured and a model resolved (503 `ai_unavailable`). A gated request writes
nothing.

**Pipeline** (each step recorded as `{key, kind: python|provider|ai, status, duration_ms,
note}`):

1. `load_trip` (python): stops, places, a centre (the day's stops, else all stops with
   coordinates, else the start location; none → 422 `validation`).
2. `candidates` (provider): Google Nearby Search (≤ 20, popularity; distance for hidden gems)
   or Overpass, within `radius_km` (default 15, max 50; Overpass ≤ 10 km).
3. `filter` (python, `pure.filter_candidates`): drops places already saved or in the trip (same
   provider id, or same normalised name within 75 m), too far, permanently / temporarily closed,
   outside the rating filters; scores rating (60 %) and closeness (40 %); keeps 15 as `c1…`.
   Nothing left → the model step is skipped (no call).
4. `rank` (ai): the model may only pick candidate **keys** (≤ 10, unique) with a reason and a
   relevance (0–1), and name ≤ 5 extra places. Strict JSON, validated; anything else (unknown
   key, duplicate key, unreadable answer) is 502 `invalid_model_output`, recorded.
5. `verify` (provider): each extra name is searched near the trip; found within the radius and
   not a duplicate → a verified suggestion `v1…`; otherwise → `unverified: [{name, reason}]`,
   never a suggestion.
6. `schedule` (python, `pure.suggest_slots`): `suggested_day` / `suggested_window` only inside
   the trip's dates, only between 09:00 and 20:00, never over a timed stop, only while the
   place is open (when its hours are known), untimed stops using their duration (else 60 min)
   of the day's capacity; otherwise null. `distance_km` / `travel_min` from the day's stops
   (else the centre), `estimate: true`.

`review_itinerary`: `analyse` (python: conflicts, legs and totals per day) then `review` (ai,
≤ 1,500 characters); every number in the review must occur in the data sent (trip dates may be
quoted as dates), the Fitness grounding rule; otherwise 502 `invalid_model_output`.

**What the model sees:** the action, destinations, trip days, stop names / categories / days /
times, candidate keys, names, categories, ratings, distances and **coarse coordinates (2
decimals)**, and the person's own `instructions` when they typed them (masked with numbered
tokens first; the gateway redacts everything again). Never notes, never other rows.

**Never modifies the trip.** A run only writes its own row. `/accept` saves the picked places
(reusing duplicates) and adds stops with exactly the `day` / `time` sent.

**Accounting.** Model: `PLACES_AI_MODEL` (blank = `AI_MODEL_FAST`, else `AI_MODEL_ROUTER`) for
`fast`, `PLACES_AI_MODEL_CAPABLE` (blank = `AI_MODEL_MAIN`) for `capable`; the person's tier
from the preferences, or `model` on the request. Calls go through the Claude gateway with agent
`places:<action>`, budget `places` (default cap 0 = refused), attribution
`AiPurpose.human_reasoning` + `AiNecessity.user_requested` (category `workflow`, since the call
is bound to a run). `input_tokens`, `output_tokens` and `cost_usd` are **null when unknown**
(no call, or a call that failed without usage, e.g. a timeout), never 0; `ai_used` is true
when a request may have reached the model. `usage_ids` link the run to its `ai.usage` rows.
`GET /trips/ai/preferences` `budget.spent_usd` is this month's spend of the whole `places`
budget (ai.usage has no user).

**Cancellation.** `POST /{id}/suggest/{run_ref}/cancel` sets a Redis flag (and the Observatory
run's `cancel_requested`) checked before every step and between extra-name lookups; the run
ends `cancelled` (201 with `status: "cancelled"`). A model call in flight is not interrupted.
Accepting from a cancelled run is 409 `cancelled`.

**Agents Assembler.** `AgentSpec("places", "Trip Assistant", "llm")` heartbeats from the API
process (details: enabled, models, actions, providers configured) and is paused at
`/api/agents/places/pause`. Each AI run records an agent run without user id or trip content.
The orchestrator lists it as `places` (internal, role `user`, actions `places.<action>`).

## Observatory integration

**Outcome: integrated.** Each suggestion run is also an `orch.tasks` row **owned by the
person** (`owner_user_id`), so it appears in `/api/v1/observatory/runs` and
`/runs/{run_id}` for that person (and admins), with:

- one `orch.task_steps` row per step (`name` = step key, `agent_id` = `places`, `action` =
  `places.<step>`, status, start / finish, `output: {kind, note, duration_ms}`; Python steps
  name the built-in plugin that implements them, e.g. `places.trip.conflicts@1.0.0`);
- `orch.task_events` (`created`, `step_started`, `step_succeeded` / `step_failed`, and the final
  status) with the run's `correlation_id`;
- the AI call bound through `TraceContext(correlation_id, run_id = orch task id, step_id,
  agent_id="places")` + `ai_purpose(...)`, so its `ai.usage` row carries `run_id`, `step_id`
  and `correlation_id`; tokens and cost show as unknown when they are.

Why the orchestrator worker never executes these rows: they are written directly by the API in
status `running` **with no lease and no `next_run_at`**, then moved to `succeeded` / `failed` /
`cancelled` when the run ends. `claim_due` only claims `queued` tasks, `recover_expired` only
`running` tasks whose `locked_until` is in the past (NULL never is), and the per-owner running
cap counts only leased tasks, so the worker neither claims, recovers nor counts them. A user's
orchestrator cancel sets `cancel_requested`, which the run also honours. If the API process
dies mid-run, the daily cleanup fails runs stuck in `running` for more than 15 minutes (and
their orch rows). If writing the orch rows fails, the run continues without them (`run_id`
null) and the correlation id still ties its ai.usage rows together.

**No workflow version is registered** for the Trip Assistant: a Phase 2 workflow definition is
a sequence of plugin steps pinned to registered plugin versions and executed by the worker
(`app/plugins/workflows.py`), while this pipeline has provider and model steps that plugins may
not perform (no network, no AI in plugin handlers) and must answer synchronously. The runs are
therefore ad-hoc orch tasks (`workflow_id` null, title `Trip Assistant: <action>`). The
deterministic parts are registered as built-in plugins (below) so a future workflow can use
them.

## Built-in plugins

`app/plugins/library/places.py` registers the pure logic (`app/places/pure.py`) as
deterministic, in-process built-ins (version 1.0.0, no network / AI / DB imports; covered by the
generic plugin-library tests): `places.maps_url.parse`, `places.geo.legs`, `places.route.order`,
`places.dedupe`, `places.trip.conflicts`, `places.hours.check`, `places.candidates.filter`,
`places.schedule.suggest`. New capability tags: `geo.parse.maps_url`, `geo.distance`,
`geo.route.order`, `geo.dedupe`, `geo.hours.check`, `trip.conflicts`,
`trip.candidates.filter`, `trip.schedule.suggest`. The API services call the same functions
directly.

## Settings

All in `.env` (`app/places/settings.py`, the same variable names). They are not in the admin
settings registry: `app/core/config.py` is in the integrity closure of a released built-in plugin
(`document.spreadsheet.text@1.0.0`, through `app/services/chat_attachments.py`), and production
records closure checksums once, so Places cannot add fields or budgets there. For the same
reason the Trip Assistant's cap is `PLACES_AI_BUDGET_USD`, not a key of `AI_AGENT_BUDGETS_USD`.
Change them in `.env` and restart the API and the worker.

| Key | Default | What |
|---|---|---|
| `GOOGLE_MAPS_API_KEY` | unset | Places API (New) key (secret); unset = OpenStreetMap only |
| `PLACES_ROUTES_ENABLED` | `false` | Routes API legs (billed) |
| `PLACES_OSM_ENABLED` | `true` | Nominatim / Overpass / Commons |
| `NOMINATIM_CONTACT` | blank | e-mail or URL added to the User-Agent |
| `NOMINATIM_USER_AGENT` | `AureonAgentsAssembler/1.0 (self-hosted)` | identifying User-Agent |
| `PLACES_AI_ENABLED` | `false` | the Trip Assistant for everyone |
| `PLACES_AI_BUDGET_USD` | 0 (refused) | monthly cap of the `places` budget (USD) |
| `PLACES_AI_MODEL` | blank = `AI_MODEL_FAST`, else `AI_MODEL_ROUTER` | the fast tier (must be priced) |
| `PLACES_AI_MODEL_CAPABLE` | blank = `AI_MODEL_MAIN` | the capable tier (must be priced) |
| `PLACES_AI_REQUESTS_PER_MINUTE` | 10 | per user, all actions |
| `PLACES_HTTP_TIMEOUT_SECONDS` | 10 | provider and short-link timeouts |
| `PLACES_RESOLVE_PER_MINUTE` | 30 | resolve + search per user |
| `PLACES_EXPORT_PER_HOUR` | 5 | exports per user |
| `PLACES_GOOGLE_CACHE_DAYS` | 30 (max 30) | Google content lifetime |
| `PLACES_GOOGLE_REFRESH_DAYS` | 28 | refresh-on-read threshold |
| `PLACES_SUGGESTION_RETENTION_DAYS` | 30 (max 30) | suggestion runs (they hold previews) |
| `PLACES_CLEANUP_CRON` | `41 4 * * *` | the daily `places-cache-cleanup` job (scheduler timezone) |

The 8 Places plugin capabilities live in `app/plugins/library/places.py`
(`PLACES_CAPABILITIES`), not in `types.CAPABILITIES`, for the same closure reason; the 8
`places.*` entries are in `app/plugins/catalogue.lock.json` and no released closure changed.

Per-user consent, action switches and the model tier live in `places.ai_preferences`.
Egress: [egress.md](egress.md) lists the hosts.

## Expected costs

- **Without a Google key:** providers are free (OSM / Wikimedia policies apply); the Trip
  Assistant costs only Claude tokens.
- **With a Google key:** see the table in [places/providers.md](places/providers.md#expected-costs-list-prices-verify-monthly-free-caps-per-sku-apply-first):
  about $0.04 per resolved link, $0.07 per search, $0.02 per saved place per 28 days when
  opened, up to ~$0.02 per photo per hour, $0.04–0.31 per Trip Assistant run in provider calls.
- **Claude:** a candidate run sends roughly 2–4k input tokens and receives ≤ 2k (usually a few
  hundred). On `claude-haiku-5-5` ($0.10 / $0.50 per million) that is well under $0.01; on the
  capable tier (`claude-opus-5-5`, $4 / $20) about $0.01–0.05. The default `places` cap of 0
  refuses everything until the owner sets one.

## Deviations from the contract

1. **Extra output fields (additive):** `SuggestionRun` has `client_id`, `trip_id`, `conflicts`
   (the `conflicts` action and `review_itinerary`), `order` (`[{day, stop_ids}]`, the
   `optimize_order` action) and `finished_at`. `TripLeg` has `day`. The AI preferences have
   `consented_at` and `models` (`{fast, capable}` model ids). `Stop` has `created_at` /
   `updated_at`; `Collection` and `Trip` carry everything in the contract.
2. **Action results:** the contract's `SuggestionRun` has no field for an order or conflicts;
   they are returned in the new `order` / `conflicts` fields (nothing is ever applied: send the
   order with `PUT /schedule` to use it).
3. **Python-only actions skip every gate** (they make no model call); every other action is
   gated. Paused agent, Claude not configured or no model are 503 `ai_unavailable` (no
   `ai_paused` code in the contract).
4. **Errors after a run started** (provider failure, invalid model output, budget refused by
   the gateway, timeout) are recorded on the run (`status: failed`, `error`) and answered as the
   HTTP error with `detail.run_id`. A cancelled run answers **201** with `status: "cancelled"`.
   A timeout is 504 `ai_unavailable`; Claude rate-limiting is 429 `rate_limited`; an unexpected
   crash is 500 `internal_error`.
5. **Cancel route:** `{run_id}` may also be the `client_id` sent to `/suggest` (the id is not
   known until the synchronous call returns); the answer is 202 `{cancel_requested, run}`
   (`run` null when the run row does not exist yet; `cancel_requested: false` with the run when
   it already finished).
6. **Visits:** `POST /places/{id}/visits` answers 201 with the place, `DELETE` answers 200 with
   the place (the contract did not say).
7. `POST /trips/{id}/destinations` answers the new `Stop` (201); `PATCH /trips/{id}` answers
   `TripDetail`; `POST /trips/{id}/duplicate` answers `TripDetail` (201).
8. **A preview whose place is already saved** is reused by `/destinations` and `/accept`
   (no 409); `POST /places` still answers 409 `duplicate_place`.
9. **Moving a stop to another day clears its time** unless `time` is sent with it (PATCH and
   PUT /schedule), so a time is never carried to a day it was not chosen for. The trip's
   `version` changes with its stop list / order (see above).
10. **`confidence: "parsed"`** is never produced: an unresolvable link is 424 with
    `detail.parsed` instead (as the contract's route table says).
11. **Photo URLs in previews:** resolve fills `url` for the first 3 photos, search for the first
    photo of the first 5 results; other photos have `url: null` (cost control). Stored runs
    never keep URLs (`GET /suggestions` previews have `url: null`); use the place's photo route
    after accepting.
12. **Route without `day`:** legs for every day; `order_suggestion` over every scheduled stop
    (unscheduled and skipped stops are left out).
13. **Opening hours periods** use day 0 = Sunday (Google); OSM hours are converted to the same
    shape (unparseable OSM syntax: raw text in `weekday_text`, no periods).
14. **Additional codes/statuses:** 422 `validation` for a `custom` run without instructions, a
    trip without any location, a refresh of a manual place, a bad delete-all confirmation; 409
    `validation` when a `client_id` was used for another trip; 500 `internal_error`.
15. **Collections and suggestion lists** are paged like every list; `GET /trips` sorts by start
    date (newest first, undated first).
16. **Not implemented:** `/changes` and tombstones (optional in the contract); `upload` photos
    (`PhotoRef.source` allows it, nothing produces it).

## Tests

`tests/test_places_unit.py` (links incl. mocked short links and malicious URLs, duplicates,
haversine, ordering, hours, conflicts, slots, candidate filtering, provider adapters with
respx), `tests/test_places_db.py` (CRUD, versions, replays, duplicates, bulk, collections,
trips, schedule, duplication, routes, previews and photos with mocked providers, cache
cleanup, export / delete-all, isolation for another user and admins, composite keys in SQL),
`tests/test_places_ai_db.py` (gates before any call, budget 0, Python-only actions under
`forbid_model_calls`, the full pipeline with verified / unverified names, accept, invalid
output, unknown tokens as null, cancellation, grounding, the Observatory run), and the places
samples in `tests/test_plugins_library_unit.py`.
