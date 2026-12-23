# Places providers: rules, field masks, costs

What Places to Visit ([docs/50](../50-places.md)) does with each place-data provider, and why.
Code: `app/places/providers.py` (adapters), `app/places/links.py` (short links),
`app/services/places.py` (caching rules), `app/places/assistant.py` (Trip Assistant).

> **Verify before enabling.** The official terms and pricing pages could not be fetched from
> the build sandbox. Everything below is the best-known reading of them (late 2026). Before you
> set `GOOGLE_MAPS_API_KEY` or leave `PLACES_OSM_ENABLED` on in production, read the current
> pages linked in each section and adjust the settings (or this code) if anything changed.

## Google Maps Platform: Places API (New)

On only when `GOOGLE_MAPS_API_KEY` is set (a secret in `.env`, read by
`app/places/settings.py`; restart the API and the worker after changing it). Enable **Places API (New)** for the key, and **Routes API** only
if you turn on `PLACES_ROUTES_ENABLED`. Restrict the key to those APIs and to the server's
egress IP.

Verify: Google Maps Platform Terms of Service and Service Specific Terms (Places API: caching,
attribution), Places API (New) usage and billing (SKUs), "Policies for Places API".

### Calls and field masks

Every call sends `X-Goog-Api-Key` and a minimal `X-Goog-FieldMask`. Billing follows the most
expensive field in the mask, so each call asks only for what it needs.

| Use | Call | Field mask | SKU it lands on (verify) |
|---|---|---|---|
| Resolve a link with a name | `POST /v1/places:searchText` | `places.id` | Text Search Essentials (IDs Only) |
| Resolve / refresh one place | `GET /v1/places/{id}` | `id,displayName,formattedAddress,location,types,primaryType,rating,userRatingCount,regularOpeningHours,websiteUri,internationalPhoneNumber,photos,businessStatus` | Place Details Enterprise (rating, hours, website, phone) |
| Resolve a link with coordinates only | `POST /v1/places:searchNearby` (50 m, 1 result) then Details | search mask below | Nearby Search Enterprise + Details |
| Explicit search | `POST /v1/places:searchText` | `places.id,places.displayName,places.formattedAddress,places.location,places.types,places.primaryType,places.rating,places.userRatingCount,places.photos,places.businessStatus` | Text Search Enterprise (rating) |
| Trip Assistant candidates | `POST /v1/places:searchNearby` (≤ 50 km, ≤ 20) | the search mask + `places.regularOpeningHours` | Nearby Search Enterprise |
| Photo names for a saved place | `GET /v1/places/{id}` | `id,photos` | Place Details Pro (photos) |
| A photo URL | `GET /v1/{photo_name}/media?maxWidthPx=&skipHttpRedirect=true` → `{photoUri}` | none | Place Photos |
| Trip legs (optional) | `POST routes.googleapis.com/directions/v2:computeRoutes` | `routes.duration,routes.distanceMeters` | Compute Routes Essentials |

To spend less: drop `rating`, `regularOpeningHours`, `websiteUri`, `internationalPhoneNumber`
from `DETAILS_FIELDS` / `SEARCH_FIELDS` (Pro instead of Enterprise), at the price of no ratings,
hours or contact details (and no `closed` conflicts for Google places).

### Expected costs (list prices, verify; monthly free caps per SKU apply first)

Best-known list prices per 1,000 calls after the free monthly usage: Text Search Essentials IDs
Only free; Place Details Pro ~$17, Enterprise ~$20; Text Search / Nearby Search Pro ~$32,
Enterprise ~$35; Place Photos ~$7; Compute Routes Essentials ~$5.

| Action | Calls | ≈ USD each |
|---|---|---|
| Resolve a pasted link | IDs-only Text Search + Details Enterprise + ≤ 3 photo URLs | 0.02 + 0.021 |
| Search | Text Search Enterprise + ≤ 5 photo URLs | 0.035 + 0.035 |
| Open a saved place | nothing, unless older than 28 days: Details Enterprise | 0 / 0.02 |
| Show a photo | photo names (Details Pro, cached 1 h) + photoUri (cached 1 h) | ≤ 0.024 per hour per place |
| A Trip Assistant run | Nearby Enterprise + ≤ 5 Text Search Enterprise (extra names) + ≤ 15 photo URLs | 0.035 – 0.31 |
| Route of a day (Routes on) | one computeRoutes per leg | 0.005 per leg |

### Caching rules we follow

- **Place ID: kept indefinitely** (`places.provider_place_id`).
- **Everything else from Google** (name as provided, address, coordinates, rating and count,
  opening hours, phone, website, types, photo metadata and author attributions) is cached **at
  most 30 days** (`PLACES_GOOGLE_CACHE_DAYS`, capped at 30). `places.refreshed_at` records when
  it was fetched.
  - `GET /places/{id}` refreshes it once it is older than `PLACES_GOOGLE_REFRESH_DAYS` (28)
    when a key is set (best effort); `POST /places/{id}/refresh` does it on demand.
  - The scheduler job `places-cache-cleanup` (daily, `PLACES_CLEANUP_CRON`, always registered:
    it must run even after the key is removed) clears Google content older than 30 days that
    was not refreshed: `lat`, `lng`, `address`, `rating`, `rating_count`, `opening_hours`,
    `phone`, `website`, `photos`, `categories`; sets `provider_stale = true`. It keeps the
    place id, the name the person saved, their notes, collections, visits and trip stops.
  - Trip Assistant runs (which hold provider previews) are deleted after
    `PLACES_SUGGESTION_RETENTION_DAYS` (30). Previews remembered for "save this preview" live
    in Redis for 1 hour.
- **Photos.** Google photo bytes and `photoUri` are **never stored** in the database, and
  photo resource names (which expire) are not stored either: a saved place keeps only
  `{key: "g0", width, height, attribution}`. `GET /places/{id}/photos/{key}` re-reads the
  photo names (Redis, ≤ 1 hour), asks for a fresh `photoUri` (Redis, ≤ 1 hour) and answers a
  302 to it. Bytes never pass through Aureon.
- **Attribution.** Every Google place carries `attribution: "Google Maps"`; every photo carries
  its `authorAttributions` in `PhotoRef.attribution` (`author`, `author_url`, and a `text` such
  as "Photo: A. Photographer · Google Maps"). The app must show both.
- Google Maps HTML is never fetched or parsed (short links: only the `Location` header).

## Google Maps links

Allow-list (`app/places/pure.py` `check_maps_url`): `https` only, no userinfo, no port but
443, no IP literals (including `2130706433` / `0x7f.1` forms), ASCII hosts only:

- `maps.app.goo.gl/<code>` and `goo.gl/maps/<code>`: short links, **expanded**;
- `maps.google.<cc>`, `www.google.<cc>/maps…`, `google.<cc>/maps…`: full links, **parsed
  only, never fetched**. `<cc>` is a fixed list of Google's country domains (`com`, `de`,
  `co.in`, `com.au`, …; `GOOGLE_SUFFIXES`). An unknown suffix is refused, so a look-alike
  domain can never be accepted.

Short links (`app/places/links.py`): at most 5 hops; each hop is re-checked against the
allow-list, its host must resolve only to public addresses (private, loopback, link-local,
CGNAT, NAT64, 6to4, Teredo refused; `app/core/safe_http.py`), the connection goes to the vetted
IP with SNI and certificate checks on the host name, no environment proxies, redirects are
never followed by the client, timeouts apply, and **only the `Location` header is read** (the
body is never read). A hop to anything outside the allow-list is 400 `url_not_allowed`.

Parsing (`parse_maps_url`): `/maps/place/NAME/@lat,lng,zoom/data=…!3d<lat>!4d<lng>…` (the
`!3d/!4d` place coordinates win over the `@` viewport), `!1s0x…:0x…` feature id (CID = the
second hex part), `!19sChIJ…` place id, `?cid=`, `?q=` (a name or "lat,lng"), `?ll=`,
`/maps/search/?api=1&query=…&query_place_id=…`, `?ftid=`, `/maps/@lat,lng`. `/maps/dir/…` and
other `/maps/search/…` links are 422 `unsupported_url`.

Lookup: with a key, a place id goes straight to Place Details; otherwise an IDs-only Text Search
with the parsed name and a 500 m location bias, then Details. Without a key (or when Google
fails) Nominatim near the parsed coordinates and name. When nothing answers: 424
`provider_not_configured` / `provider_unavailable` with `detail.parsed {name, lat, lng,
maps_url}` so the app can prefill a manual place.

## OpenStreetMap: Nominatim and Overpass

On while `PLACES_OSM_ENABLED` (default true). Verify: the Nominatim Usage Policy
(operations.osmfoundation.org/policies/nominatim), the Overpass API usage policy, the OSM
attribution guidelines (osmfoundation.org/wiki/Licence/Attribution_Guidelines) and the ODbL.

- **Nominatim** (`nominatim.openstreetmap.org`): at most **one request per second for the
  whole app** (a Redis slot `places:nominatim:slot`, `SET NX PX 1000`, shared by every API
  process; a local pacer when Redis is down; a request that cannot get a slot within 8 s is 429
  `rate_limited`). An identifying User-Agent: `NOMINATIM_USER_AGENT` (default
  `AureonAgentsAssembler/1.0 (self-hosted)`) plus `NOMINATIM_CONTACT` (set an e-mail or URL;
  the policy asks for a way to contact you). Responses are cached in Redis for 7 days. **No
  type-ahead**: search runs only on an explicit `POST /places/search`; reverse geocoding only
  while resolving a link. `extratags` give `opening_hours`, `website`, `phone`, `wikidata`.
- **Overpass** (`overpass-api.de`): Trip Assistant candidates when there is no Google key. One
  query at a time (a Redis lock), a radius capped at 10 km, tag filters only
  (`tourism=attraction|museum|viewpoint|gallery`, `historic=*`, `leisure=park|garden`,
  `amenity=place_of_worship`, `amenity=restaurant|cafe`, family: `tourism=zoo|theme_park|aquarium|museum`,
  `leisure=park|playground|water_park`), named features only, `out center tags`, cached a
  day; a 429 or 504 sets a 2-minute backoff during which nothing is sent.
- **Attribution:** "© OpenStreetMap contributors" on every OSM place (`attribution`).
- OSM data has no 30-day rule (ODbL); it is refreshed on demand only.
- Opening hours: the common subset of the OSM syntax (`24/7`, `Mo-Fr 09:00-17:00; Sa
  10:00-14:00`, `Su off`, several spans a day, past midnight) becomes Google-style periods;
  anything else keeps the raw text in `weekday_text` with no periods (unknown hours: no
  `closed` conflict is ever computed from them).

## Wikidata and Wikimedia Commons

Photos for OSM places: Wikidata `P18` (`wbgetclaims`) → Commons `imageinfo` (`thumburl`,
size, `extmetadata` Artist, LicenseShortName, LicenseUrl). Sequential requests with the same
identifying User-Agent, cached 7 days. A saved place keeps `{key: "c0", file, width, height,
attribution {author, license, license_url, text}}`; `GET /places/{id}/photos/c0?w=` answers a
302 to the Commons thumb. Show the author and licence (the `text` is "author · licence ·
Wikimedia Commons"). Verify: the Wikimedia User-Agent policy and the Commons reuse guidelines.

## The Trip Assistant and providers

The model never sees provider data it could repeat as fact beyond names, categories,
ratings, coarse coordinates (2 decimals) and computed distances; it may only pick candidate
keys. Any extra name it proposes is searched near the trip with the same provider before it
becomes a suggestion; unfound names come back in `unverified` and are never saved.
