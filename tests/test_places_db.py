# ruff: noqa: E501  (raw SQL statements that prove the constraints are long by nature)
"""Places to Visit and trips against the test database (docs/50-places.md): CRUD, versions,
idempotent replays, duplicates, bulk, collections, visits, trips, stops, the schedule, trip
duplication, routes, resolve / search / photos with mocked providers, the Google cache
cleanup, export and delete-all, and isolation between accounts (admins get no extra
visibility; composite keys keep it in SQL too)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import respx
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError

from app.places.providers import COMMONS, GOOGLE_PLACES, NOMINATIM
from app.places.settings import places_settings, set_places_settings
from app.services import places as svc
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_places_unit import GID, GOOGLE_PLACE, PLACE_URL


def _places(**over: Any) -> None:
    """Change Places settings for this test (app/places/settings.py; reset after each test)."""
    set_places_settings(places_settings().model_copy(update=over))


@pytest.fixture(autouse=True)
def _reset_places_settings() -> Iterator[None]:
    set_places_settings(None)
    yield
    set_places_settings(None)


pytestmark = pytest.mark.db
P = "/api/v1/places"
T = "/api/v1/trips"
# A day that is never "today": tests never depend on the current date.
D0 = date(2031, 5, 5)  # a Monday


async def _ok(r: Any, code: int = 200) -> Any:
    assert r.status_code == code, r.text
    return r.json() if r.content else None


def _manual(
    cid: str, name: str, lat: float | None = None, lng: float | None = None, **kw: Any
) -> dict[str, Any]:
    m: dict[str, Any] = {"name": name, **kw}
    if lat is not None:
        m |= {"lat": lat, "lng": lng}
    return {"client_id": cid, "manual": m}


async def _place(
    env: Env, who: str, cid: str, name: str, lat: float = 9.9195, lng: float = 78.1193, **kw: Any
) -> dict[str, Any]:
    return dict(
        await _ok(await env.send(who, "POST", P, json=_manual(cid, name, lat, lng, **kw)), 201)
    )


async def _trip(env: Env, who: str, cid: str, **kw: Any) -> dict[str, Any]:
    body = {
        "client_id": cid,
        "name": f"Trip {cid}",
        "start_date": D0.isoformat(),
        "end_date": (D0 + timedelta(days=2)).isoformat(),
        "timezone": "Asia/Kolkata",
        **kw,
    }
    return dict(await _ok(await env.send(who, "POST", T, json=body), 201))


async def _stop(
    env: Env, who: str, trip_id: str, cid: str, place_id: str, **kw: Any
) -> dict[str, Any]:
    body = {"client_id": cid, "place_id": place_id, **kw}
    return dict(
        await _ok(await env.send(who, "POST", f"{T}/{trip_id}/destinations", json=body), 201)
    )


# --- places ------------------------------------------------------------------------------------


async def test_place_crud_versions_replays_and_duplicates(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        assert (await env.clients["a"].post(P, json=_manual("x", "x"))).status_code == 403  # CSRF
        p = await _place(
            env, "a", "p1", " Meenakshi Amman Temple ", category="temple", address="Madurai"
        )
        assert p["name"] == "Meenakshi Amman Temple" and p["provider"] == "manual"
        assert p["version"] == 1 and p["visit_count"] == 0 and p["visited"] is False
        assert p["canonical_url"].startswith("https://www.google.com/maps/search/?api=1&query=")
        # Replaying the client_id answers the stored row (201), nothing new is written.
        again = await _ok(await env.send("a", "POST", P, json=_manual("p1", "Other")), 201)
        assert again["id"] == p["id"] and again["name"] == p["name"]
        # The same name (case, accents, punctuation aside) within 75 m is a duplicate.
        dup = await env.send(
            "a", "POST", P, json=_manual("p2", "meenakshi amman temple!", 9.91953, 78.11932)
        )
        assert dup.status_code == 409
        assert dup.json()["detail"] == {
            "code": "duplicate_place",
            "message": dup.json()["detail"]["message"],
            "place_id": p["id"],
        }
        far = await _place(env, "a", "p3", "Meenakshi Amman Temple", 9.9300, 78.1193)
        assert far["id"] != p["id"]
        # Another account may save the same place.
        other = await _place(env, "b", "p1", "Meenakshi Amman Temple")
        assert other["id"] != p["id"]
        # PATCH with a stale version: 409 with the version and the server row.
        u = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{P}/{p['id']}",
                json={
                    "version": 1,
                    "notes": "Shoes off",
                    "favorite": True,
                    "note_ids": ["n1", "n1", "n2"],
                },
            )
        )
        assert (u["version"], u["notes"], u["favorite"], u["note_ids"]) == (
            2,
            "Shoes off",
            True,
            ["n1", "n2"],
        )
        stale = await env.send("a", "PATCH", f"{P}/{p['id']}", json={"version": 1, "pinned": True})
        assert stale.status_code == 409
        d = stale.json()["detail"]
        assert (
            d["code"] == "stale_version"
            and d["version"] == 2
            and d["current"]["notes"] == ("Shoes off")
        )
        bad = await env.send("a", "PATCH", f"{P}/{p['id']}", json={"version": 2, "name": None})
        assert bad.status_code == 422
        # Visits: one per day, idempotent; history in the place.
        v = await _ok(
            await env.send("a", "POST", f"{P}/{p['id']}/visits", json={"visited_on": "2030-01-02"}),
            201,
        )
        v = await _ok(
            await env.send("a", "POST", f"{P}/{p['id']}/visits", json={"visited_on": "2030-01-02"}),
            201,
        )
        v = await _ok(
            await env.send("a", "POST", f"{P}/{p['id']}/visits", json={"visited_on": "2030-03-04"}),
            201,
        )
        assert (v["visit_count"], v["last_visited_on"], v["visited"]) == (2, "2030-03-04", True)
        v = await _ok(await env.send("a", "DELETE", f"{P}/{p['id']}/visits?visited_on=2030-03-04"))
        assert v["visit_count"] == 1
        listing = await _ok(await env.get("a", f"{P}?visited=true"))
        assert [x["id"] for x in listing["items"]] == [p["id"]] and listing["total"] == 1
        assert (await _ok(await env.get("a", f"{P}?q=temple&sort=name")))["total"] == 2
        assert (await _ok(await env.get("a", f"{P}?favorite=false")))["total"] == 1
        await _ok(await env.send("a", "DELETE", f"{P}/{far['id']}"), 204)
        assert (await env.get("a", f"{P}/{far['id']}")).status_code == 404


async def test_preview_save_uses_the_server_copy_and_dedupes_by_provider_id(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        _places(**{"GOOGLE_MAPS_API_KEY": SecretStr("AIza-test")})
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{GOOGLE_PLACES}/places:searchText").respond(
                200, json={"places": [{"id": GID}]}
            )
            mock.get(f"{GOOGLE_PLACES}/places/{GID}").respond(200, json=GOOGLE_PLACE)
            mock.get(url__regex=rf"{GOOGLE_PLACES}/places/{GID}/photos/.*/media").respond(
                200, json={"photoUri": "https://lh3.googleusercontent.com/p/x=w800"}
            )
            r = await _ok(
                await env.send(
                    "a",
                    "POST",
                    f"{P}/resolve",
                    json={"url": "https://maps.google.com/?q=Eiffel+Tower"},
                )
            )
        pv = r["preview"]
        assert r["provider"] == "google" and pv["provider_place_id"] == GID
        assert pv["photos"][0]["url"].startswith("https://lh3.") and pv["duplicate_of"] is None
        assert pv["attribution"] == "Google Maps"
        # The client tampers with the preview: the server's copy (kept an hour) wins.
        sent = {**pv, "rating": 1.0, "name": "Tampered"}
        p = await _ok(
            await env.send("a", "POST", P, json={"client_id": "g1", "preview": sent}), 201
        )
        assert p["name"] == "Eiffel Tower" and p["rating"] == 4.7 and p["refreshed_at"]
        assert p["photos"][0]["key"] == "g0" and "url" not in p["photos"][0]
        stored = await env.sql("SELECT photos::text, provider_place_id FROM places.places")
        assert "photoUri" not in stored[0][0] and "googleusercontent" not in stored[0][0]
        assert "places/" not in stored[0][0]  # never a photo resource name
        dup = await env.send("a", "POST", P, json={"client_id": "g2", "preview": pv})
        assert dup.status_code == 409 and dup.json()["detail"]["place_id"] == p["id"]
        # The search preview now says it is a duplicate.
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{GOOGLE_PLACES}/places:searchText").respond(
                200, json={"places": [GOOGLE_PLACE]}
            )
            mock.get(url__regex=rf"{GOOGLE_PLACES}/places/{GID}/photos/.*/media").respond(
                200, json={"photoUri": "https://lh3.googleusercontent.com/p/x=w800"}
            )
            found = await _ok(
                await env.send(
                    "a",
                    "POST",
                    f"{P}/search",
                    json={"q": "eiffel", "near": {"lat": 48.8, "lng": 2.3}},
                )
            )
        assert found["items"][0]["duplicate_of"] == p["id"]
        # Photos: a 302 to a photoUri fetched now (names re-read on demand, never stored).
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{GOOGLE_PLACES}/places/{GID}").respond(200, json=GOOGLE_PLACE)
            mock.get(url__regex=rf"{GOOGLE_PLACES}/places/{GID}/photos/.*/media").respond(
                200, json={"photoUri": "https://lh3.googleusercontent.com/p/y=w400"}
            )
            ph = await env.get("a", f"{P}/{p['id']}/photos/g0?w=400")
        assert ph.status_code == 302 and ph.headers["location"].endswith("y=w400")
        assert (await env.get("b", f"{P}/{p['id']}/photos/g0")).status_code == 404
        assert (await env.get("a", f"{P}/{p['id']}/photos/g9")).status_code == 404


async def test_resolve_errors_and_osm_fallback(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        bad = await env.send("a", "POST", f"{P}/resolve", json={"url": "http://maps.google.com/x"})
        assert bad.status_code == 400 and bad.json()["detail"]["code"] == "url_not_allowed"
        bad = await env.send(
            "a", "POST", f"{P}/resolve", json={"url": "https://www.google.com/maps/dir/a/b"}
        )
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "unsupported_url"
        bad = await env.send("a", "POST", f"{P}/resolve", json={"url": "not a link"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_url"
        # No key, OSM on: Nominatim (+ a Commons photo through Wikidata).
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{NOMINATIM}/search").respond(
                200,
                json=[
                    {
                        "osm_type": "way",
                        "osm_id": 12,
                        "lat": "9.9195",
                        "lon": "78.1193",
                        "category": "amenity",
                        "type": "place_of_worship",
                        "name": "Meenakshi Amman Temple",
                        "extratags": {
                            "religion": "hindu",
                            "wikidata": "Q2",
                            "opening_hours": "Mo-Su 05:00-22:00",
                        },
                    }
                ],
            )
            mock.get(url__regex=r"https://www\.wikidata\.org/.*").respond(
                200,
                json={"claims": {"P18": [{"mainsnak": {"datavalue": {"value": "Temple.jpg"}}}]}},
            )
            mock.get(COMMONS).respond(
                200,
                json={
                    "query": {
                        "pages": {
                            "1": {
                                "imageinfo": [
                                    {
                                        "thumburl": "https://upload.wikimedia.org/t.jpg",
                                        "width": 1000,
                                        "height": 750,
                                        "extmetadata": {
                                            "Artist": {"value": "Jane"},
                                            "LicenseShortName": {"value": "CC BY 4.0"},
                                            "LicenseUrl": {
                                                "value": "https://creativecommons.org/by/4.0"
                                            },
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
            )
            r = await _ok(await env.send("a", "POST", f"{P}/resolve", json={"url": PLACE_URL}))
            pv = r["preview"]
            assert r["provider"] == "osm" and pv["category"] == "temple"
            assert pv["attribution"] == "© OpenStreetMap contributors"
            assert (
                pv["photos"][0]["source"] == "commons"
                and pv["photos"][0]["attribution"]["author"] == "Jane"
            )
            p = await _ok(
                await env.send("a", "POST", P, json={"client_id": "o1", "preview": pv}), 201
            )
            assert p["photos"][0]["attribution"]["license"] == "CC BY 4.0"
            ph = await env.get("a", f"{P}/{p['id']}/photos/c0?w=300")
            assert (
                ph.status_code == 302
                and ph.headers["location"] == "https://upload.wikimedia.org/t.jpg"
            )
        # No provider at all: 424 with the parsed place for a manual add.
        _places(**{"PLACES_OSM_ENABLED": False})
        r = await env.send("a", "POST", f"{P}/resolve", json={"url": PLACE_URL})
        assert r.status_code == 424
        d = r.json()["detail"]
        assert (
            d["code"] == "provider_not_configured"
            and d["parsed"]["name"] == "Meenakshi Amman Temple"
        )
        assert d["parsed"]["lat"] == 9.9195045 and d["parsed"]["maps_url"] == PLACE_URL
        s = await env.send("a", "POST", f"{P}/search", json={"q": "temple"})
        assert s.status_code == 424 and s.json()["detail"]["code"] == "provider_not_configured"
        prov = await _ok(await env.get("a", f"{P}/providers"))
        assert prov["google"] == {"configured": False, "routes_enabled": False}
        assert prov["osm"] == {"enabled": False}


async def test_lookups_are_rate_limited(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        _places(**{"PLACES_RESOLVE_PER_MINUTE": 2, "PLACES_OSM_ENABLED": False})
        codes = [
            (await env.send("a", "POST", f"{P}/resolve", json={"url": PLACE_URL})).status_code
            for _ in range(3)
        ]
        assert codes[:2] == [424, 424]
        r = await env.send("a", "POST", f"{P}/resolve", json={"url": PLACE_URL})
        assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
        assert int(r.headers["retry-after"]) >= 1


async def test_bulk_and_collections(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        a1 = await _place(env, "a", "a1", "One", 10.0, 78.0)
        a2 = await _place(env, "a", "a2", "Two", 10.1, 78.0)
        b1 = await _place(env, "b", "b1", "Theirs", 10.2, 78.0)
        c = await _ok(
            await env.send(
                "a",
                "POST",
                f"{P}/collections",
                json={"client_id": "c1", "name": "Madurai", "icon": "temple"},
            ),
            201,
        )
        assert c["place_count"] == 0 and c["position"] == 0
        again = await _ok(
            await env.send("a", "POST", f"{P}/collections", json={"client_id": "c1", "name": "x"}),
            201,
        )
        assert again["id"] == c["id"]
        r = await _ok(
            await env.send(
                "a",
                "POST",
                f"{P}/bulk",
                json={
                    "ids": [a1["id"], a2["id"], b1["id"]],
                    "action": "add_to_collection",
                    "collection_id": c["id"],
                },
            )
        )
        assert r == {"updated": 2}  # someone else's id is ignored
        r = await _ok(
            await env.send("a", "POST", f"{P}/bulk", json={"ids": [a1["id"]], "action": "favorite"})
        )
        assert r == {"updated": 1}
        r = await _ok(
            await env.send("a", "POST", f"{P}/bulk", json={"ids": [a1["id"]], "action": "favorite"})
        )
        assert r == {"updated": 0}  # nothing changed
        listed = await _ok(await env.get("a", f"{P}?collection_id={c['id']}"))
        assert {x["id"] for x in listed["items"]} == {a1["id"], a2["id"]}
        assert all(c["id"] in x["collection_ids"] for x in listed["items"])
        cols = await _ok(await env.get("a", f"{P}/collections"))
        assert cols["items"][0]["place_count"] == 2
        # B cannot use A's collection, nor see it.
        r = await env.send(
            "b",
            "POST",
            f"{P}/bulk",
            json={"ids": [b1["id"]], "action": "add_to_collection", "collection_id": c["id"]},
        )
        assert r.status_code == 404
        assert (await _ok(await env.get("b", f"{P}/collections")))["items"] == []
        pc = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{P}/collections/{c['id']}",
                json={"version": c["version"] + 1, "cover_place_id": a1["id"]},
            )
        )
        assert pc["cover_place_id"] == a1["id"]
        stale = await env.send(
            "a", "PATCH", f"{P}/collections/{c['id']}", json={"version": 1, "name": "x"}
        )
        assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_version"
        cover = await env.send(
            "a",
            "PATCH",
            f"{P}/collections/{c['id']}",
            json={"version": pc["version"], "cover_place_id": b1["id"]},
        )
        assert cover.status_code == 404
        r = await _ok(
            await env.send("a", "POST", f"{P}/bulk", json={"ids": [a2["id"]], "action": "delete"})
        )
        assert r == {"updated": 1}
        assert (await _ok(await env.get("a", f"{P}/collections")))["items"][0]["place_count"] == 1
        await _ok(await env.send("a", "DELETE", f"{P}/collections/{c['id']}"), 204)
        assert (await _ok(await env.get("a", f"{P}/{a1['id']}")))["collection_ids"] == []


# --- trips ---------------------------------------------------------------------------------------


async def test_trips_stops_schedule_route_and_duplicate(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        temple = await _place(env, "a", "t", "Temple", 9.9195, 78.1193)
        museum = await _place(env, "a", "m", "Museum", 9.9300, 78.1390)
        palace = await _place(env, "a", "pa", "Palace", 9.9149, 78.1238)
        trip = await _trip(env, "a", "trip1", destinations=["Madurai", "Madurai"])
        assert trip["destinations"] == ["Madurai"] and trip["stop_count"] == 0
        bad = await env.send(
            "a", "POST", T, json={"client_id": "x", "name": "x", "timezone": "Mars/Base"}
        )
        assert bad.status_code == 422
        bad = await env.send(
            "a",
            "POST",
            T,
            json={
                "client_id": "x",
                "name": "x",
                "start_date": "2031-05-05",
                "end_date": "2031-05-01",
            },
        )
        assert bad.status_code == 422
        tid = trip["id"]
        s1 = await _stop(
            env, "a", tid, "s1", temple["id"], day=D0.isoformat(), time="09:00", duration_min=90
        )
        s2 = await _stop(
            env, "a", tid, "s2", museum["id"], day=D0.isoformat(), time="10:00", duration_min=60
        )
        s3 = await _stop(env, "a", tid, "s3", palace["id"])
        assert (s1["position"], s2["position"], s3["position"], s3["day"], s3["time"]) == (
            0,
            1,
            0,
            None,
            None,
        )
        again = await _stop(env, "a", tid, "s1", palace["id"])
        assert again["id"] == s1["id"]  # replay
        detail = await _ok(await env.get("a", f"{T}/{tid}"))
        assert [x["id"] for x in detail["stops"]] == [s1["id"], s2["id"], s3["id"]]
        assert {p["id"] for p in detail["places"]} == {temple["id"], museum["id"], palace["id"]}
        assert [c["kind"] for c in detail["conflicts"]] == ["overlap"]
        assert detail["version"] == 4  # create + 3 stops (the replay changed nothing)
        # Stop edits need the stop's version; day null = unscheduled.
        u = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{T}/{tid}/destinations/{s2['id']}",
                json={"version": 1, "time": "11:00", "calendar_doc_id": "cal-1"},
            )
        )
        assert u["time"] == "11:00" and u["calendar_doc_id"] == "cal-1" and u["version"] == 2
        st = await env.send("a", "PATCH", f"{T}/{tid}/destinations/{s2['id']}", json={"version": 1})
        assert st.status_code == 409 and st.json()["detail"]["current"]["time"] == "11:00"
        # Bulk reorder: the trip's version guards the order.
        detail = await _ok(await env.get("a", f"{T}/{tid}"))
        day1 = (D0 + timedelta(days=1)).isoformat()
        body = {
            "version": detail["version"],
            "stops": [
                {"id": s3["id"], "day": D0.isoformat(), "position": 0},
                {"id": s1["id"], "day": D0.isoformat(), "position": 1},
                {"id": s2["id"], "day": day1, "position": 0, "time": None},
            ],
        }
        out = await _ok(await env.send("a", "PUT", f"{T}/{tid}/schedule", json=body))
        assert [(x["id"], x["day"], x["position"]) for x in out["stops"]] == [
            (s3["id"], D0.isoformat(), 0),
            (s1["id"], D0.isoformat(), 1),
            (s2["id"], day1, 0),
        ]
        assert out["version"] == detail["version"] + 1 and out["conflicts"] == []
        st = await env.send("a", "PUT", f"{T}/{tid}/schedule", json=body)
        assert st.status_code == 409 and st.json()["detail"]["code"] == "stale_version"
        foreign = await env.send(
            "a",
            "PUT",
            f"{T}/{tid}/schedule",
            json={
                "version": out["version"],
                "stops": [{"id": str(uuid.uuid4()), "day": None, "position": 0}],
            },
        )
        assert foreign.status_code == 404
        # Route: legs per day between consecutive stops, always estimates.
        route = await _ok(await env.get("a", f"{T}/{tid}/route"))
        assert [(x["from_stop"], x["to_stop"]) for x in route["legs"]] == [(s3["id"], s1["id"])]
        leg = route["legs"][0]
        assert leg["estimate"] is True and leg["method"] == "haversine" and leg["distance_km"] > 0
        assert sorted(route["order_suggestion"]) == sorted([s1["id"], s2["id"], s3["id"]])
        day_route = await _ok(await env.get("a", f"{T}/{tid}/route?day={day1}"))
        assert day_route["legs"] == [] and day_route["order_suggestion"] == [s2["id"]]
        # Status completed stamps completed_at.
        done = await _ok(
            await env.send(
                "a", "PATCH", f"{T}/{tid}", json={"version": out["version"], "status": "completed"}
            )
        )
        assert done["status"] == "completed" and done["completed_at"]
        # Duplicate with a new start date: days shift by the same offset.
        new_start = D0 + timedelta(days=30)
        dup = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{tid}/duplicate",
                json={"client_id": "dup1", "name": "Again", "start_date": new_start.isoformat()},
            ),
            201,
        )
        assert dup["start_date"] == new_start.isoformat()
        assert dup["end_date"] == (new_start + timedelta(days=2)).isoformat()
        assert dup["status"] == "planned" and dup["completed_at"] is None
        assert sorted(x["day"] for x in dup["stops"]) == sorted(
            [
                new_start.isoformat(),
                new_start.isoformat(),
                (new_start + timedelta(days=1)).isoformat(),
            ]
        )
        assert all(x["calendar_doc_id"] is None for x in dup["stops"])
        # Without a start date every stop becomes unscheduled.
        loose = await _ok(
            await env.send(
                "a", "POST", f"{T}/{tid}/duplicate", json={"client_id": "dup2", "name": "Loose"}
            ),
            201,
        )
        assert {x["day"] for x in loose["stops"]} == {None} and loose["start_date"] is None
        assert sorted(x["position"] for x in loose["stops"]) == [0, 1, 2]
        # Deleting a place removes its stops and moves the trip's version.
        await _ok(await env.send("a", "DELETE", f"{P}/{palace['id']}"), 204)
        after = await _ok(await env.get("a", f"{T}/{tid}"))
        assert after["stop_count"] == 2 and after["version"] == done["version"] + 1
        # Visit linked to a trip.
        v = await _ok(
            await env.send(
                "a",
                "POST",
                f"{P}/{temple['id']}/visits",
                json={"visited_on": D0.isoformat(), "trip_id": tid},
            ),
            201,
        )
        assert tid in v["trip_ids"] and dup["id"] in v["trip_ids"]
        # Deleting the trip keeps the places and the visit (trip link cleared).
        await _ok(await env.send("a", "DELETE", f"{T}/{tid}"), 204)
        rows = await env.sql("SELECT trip_id FROM places.place_visits")
        assert rows == [(None,)]
        listed = await _ok(await env.get("a", f"{T}?status=planned"))
        assert listed["total"] == 2


async def test_add_destination_from_preview_reuses_duplicates(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        saved = await _place(env, "a", "p", "Gandhi Museum", 9.9300, 78.1390)
        trip = await _trip(env, "a", "t")
        pv = {
            "provider": "osm",
            "provider_place_id": "N42",
            "name": "gandhi museum",
            "lat": 9.93001,
            "lng": 78.13901,
            "category": "museum",
        }
        x = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/destinations",
                json={"client_id": "s", "preview": pv},
            ),
            201,
        )
        assert x["place_id"] == saved["id"]  # the duplicate was reused, not a 409
        new = {**pv, "provider_place_id": "N43", "name": "Vandiyur Lake", "lat": 9.93, "lng": 78.15}
        y = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/destinations",
                json={"client_id": "s2", "preview": new},
            ),
            201,
        )
        p = await _ok(await env.get("a", f"{P}/{y['place_id']}"))
        assert (
            p["provider"] == "osm"
            and p["name"] == "Vandiyur Lake"
            and p["trip_ids"] == [trip["id"]]
        )


# --- isolation ---------------------------------------------------------------------------------


async def test_every_route_is_404_for_another_account_and_admins(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        p = await _place(env, "a", "p", "Mine")
        c = await _ok(
            await env.send("a", "POST", f"{P}/collections", json={"client_id": "c", "name": "Col"}),
            201,
        )
        t = await _trip(env, "a", "t")
        x = await _stop(env, "a", t["id"], "s", p["id"], day=D0.isoformat())
        await _ok(
            await env.send("a", "POST", f"{P}/{p['id']}/visits", json={"visited_on": "2030-01-01"}),
            201,
        )
        run_id = str(uuid.uuid4())
        calls = [
            ("GET", f"{P}/{p['id']}", None),
            ("PATCH", f"{P}/{p['id']}", {"version": 1, "notes": "x"}),
            ("DELETE", f"{P}/{p['id']}", None),
            ("POST", f"{P}/{p['id']}/refresh", None),
            ("GET", f"{P}/{p['id']}/photos/g0", None),
            ("POST", f"{P}/{p['id']}/visits", {"visited_on": "2030-01-01"}),
            ("DELETE", f"{P}/{p['id']}/visits?visited_on=2030-01-01", None),
            ("PATCH", f"{P}/collections/{c['id']}", {"version": 1, "name": "x"}),
            ("DELETE", f"{P}/collections/{c['id']}", None),
            ("GET", f"{T}/{t['id']}", None),
            ("PATCH", f"{T}/{t['id']}", {"version": 1, "name": "x"}),
            ("DELETE", f"{T}/{t['id']}", None),
            ("POST", f"{T}/{t['id']}/duplicate", {"client_id": "d", "name": "x"}),
            ("POST", f"{T}/{t['id']}/destinations", {"client_id": "z", "place_id": p["id"]}),
            ("PATCH", f"{T}/{t['id']}/destinations/{x['id']}", {"version": 1, "note": "x"}),
            ("DELETE", f"{T}/{t['id']}/destinations/{x['id']}", None),
            ("PUT", f"{T}/{t['id']}/schedule", {"version": 2, "stops": []}),
            ("GET", f"{T}/{t['id']}/route", None),
            ("POST", f"{T}/{t['id']}/suggest", {"client_id": "r", "action": "conflicts"}),
            ("POST", f"{T}/{t['id']}/suggest/{run_id}/cancel", None),
            ("GET", f"{T}/{t['id']}/suggestions", None),
            ("POST", f"{T}/{t['id']}/suggestions/{run_id}/accept", {"items": [{"key": "c1"}]}),
        ]
        for who in ("b", "admin"):
            for method, url, body in calls:
                r = (
                    await env.send(who, method, url, json=body)
                    if body is not None
                    else await env.send(who, method, url)
                )
                assert r.status_code == 404, (who, method, url, r.text)
                assert r.json()["detail"]["code"] == "not_found"
            # B's own trip may not use A's place, even through the stop route.
            bt = await _trip(env, who, f"t-{who}")
            r = await env.send(
                who,
                "POST",
                f"{T}/{bt['id']}/destinations",
                json={"client_id": f"z-{who}", "place_id": p["id"]},
            )
            assert r.status_code == 404
            assert (await _ok(await env.get(who, P)))["total"] == 0
        # Everything of A's is still there.
        assert (await _ok(await env.get("a", f"{T}/{t['id']}")))["stop_count"] == 1
        assert (await _ok(await env.get("a", f"{P}/{p['id']}")))["visit_count"] == 1


async def test_composite_keys_hold_in_sql(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        p = await _place(env, "a", "p", "Mine")
        t = await _trip(env, "a", "t")
        c = await _ok(
            await env.send("a", "POST", f"{P}/collections", json={"client_id": "c", "name": "C"}),
            201,
        )
        b = str(env.ids["b"])
        for stmt in (
            f"INSERT INTO places.trip_stops (user_id, trip_id, place_id) VALUES ('{b}', '{t['id']}', '{p['id']}')",
            f"INSERT INTO places.place_visits (user_id, place_id, visited_on) VALUES ('{b}', '{p['id']}', '2030-01-01')",
            f"INSERT INTO places.collection_places (collection_id, place_id, user_id) VALUES ('{c['id']}', '{p['id']}', '{b}')",
            f"INSERT INTO places.suggestion_runs (user_id, trip_id, client_id, action, correlation_id) "
            f"VALUES ('{b}', '{t['id']}', 'x', 'conflicts', gen_random_uuid())",
            f"UPDATE places.trips SET cover_place_id = '{p['id']}', user_id = '{b}' WHERE id = '{t['id']}'",
        ):
            with pytest.raises(DBAPIError):
                await env.sql(stmt)
        # One saved place per provider place per account, even in SQL.
        a = str(env.ids["a"])
        await env.sql(
            f"INSERT INTO places.places (user_id, name, provider, provider_place_id) VALUES ('{a}', 'x', 'osm', 'N1')"
        )
        with pytest.raises(DBAPIError):
            await env.sql(
                f"INSERT INTO places.places (user_id, name, provider, provider_place_id) VALUES ('{a}', 'y', 'osm', 'N1')"
            )
        # Deleting the cover place clears only the cover, never the owner.
        await env.sql(
            f"UPDATE places.trips SET cover_place_id = '{p['id']}' WHERE id = '{t['id']}'"
        )
        await _ok(await env.send("a", "DELETE", f"{P}/{p['id']}"), 204)
        assert await env.sql(
            f"SELECT user_id, cover_place_id FROM places.trips WHERE id = '{t['id']}'"
        ) == [(env.ids["a"], None)]


# --- cache rules, export, delete-all -------------------------------------------------------------


async def test_google_cache_cleanup_and_refresh_on_read(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        a = str(env.ids["a"])
        await env.sql(
            "INSERT INTO places.places (user_id, name, provider, provider_place_id, lat, lng, "
            "address, rating, phone, website, photos, notes, refreshed_at) VALUES "
            f"('{a}', 'My Eiffel', 'google', '{GID}', 48.85, 2.29, 'Paris', 4.7, '+33', "
            '\'https://x\', \'[{"key": "g0", "source": "google"}]\', \'mine\', '
            "now() - interval '31 days'), "
            f"('{a}', 'Fresh', 'google', 'ChIJfreshfresh00', 1, 1, 'A', 4, NULL, NULL, '[]', '', now()), "
            f"('{a}', 'Old OSM', 'osm', 'N5', 2, 2, 'B', NULL, NULL, NULL, '[]', '', now() - interval '90 days')"
        )
        out = await svc.cleanup(env.maker, places_settings())
        assert out["google_cleared"] == 1
        rows = await env.sql(
            "SELECT name, provider_place_id, lat, lng, address, rating, phone, website, photos::text, "
            "notes, provider_stale FROM places.places ORDER BY name"
        )
        assert rows[0] == ("Fresh", "ChIJfreshfresh00", 1, 1, "A", 4, None, None, "[]", "", False)
        assert rows[1] == ("My Eiffel", GID, None, None, None, None, None, None, "[]", "mine", True)
        assert rows[2][0] == "Old OSM" and rows[2][2] == 2  # OSM data has no 30-day rule
        assert (await svc.cleanup(env.maker, places_settings()))["google_cleared"] == 0
        # With a key, reading a stale Google place refreshes it (the person's name stays).
        _places(**{"GOOGLE_MAPS_API_KEY": SecretStr("AIza-test")})
        pid = (await _ok(await env.get("a", f"{P}?q=Eiffel")))["items"][0]["id"]
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{GOOGLE_PLACES}/places/{GID}").respond(200, json=GOOGLE_PLACE)
            p = await _ok(await env.get("a", f"{P}/{pid}"))
        assert p["name"] == "My Eiffel" and p["provider_stale"] is False and p["lat"] == 48.8584
        assert p["notes"] == "mine" and p["rating"] == 4.7
        # A failing provider keeps the stored row (best effort).
        await env.sql("UPDATE places.places SET refreshed_at = now() - interval '29 days'")
        with respx.mock() as mock:
            mock.get(f"{GOOGLE_PLACES}/places/{GID}").respond(500)
            p2 = await _ok(await env.get("a", f"{P}/{pid}"))
        assert p2["lat"] == 48.8584
        with respx.mock() as mock:
            mock.get(f"{GOOGLE_PLACES}/places/{GID}").respond(500)
            r = await env.send("a", "POST", f"{P}/{pid}/refresh")
        assert r.status_code == 424 and r.json()["detail"]["code"] == "provider_unavailable"
        manual = await _place(env, "a", "m", "Manual")
        r = await env.send("a", "POST", f"{P}/{manual['id']}/refresh")
        assert r.status_code == 422


async def test_suggestion_runs_expire_and_stuck_runs_fail(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        t = await _trip(env, "a", "t")
        a = str(env.ids["a"])
        await env.sql(
            "INSERT INTO places.suggestion_runs (user_id, trip_id, client_id, action, status, "
            f"correlation_id, created_at) VALUES ('{a}', '{t['id']}', 'old', 'nearby', 'succeeded', "
            "gen_random_uuid(), now() - interval '31 days'), "
            f"('{a}', '{t['id']}', 'stuck', 'nearby', 'running', gen_random_uuid(), "
            "now() - interval '1 hour')"
        )
        out = await svc.cleanup(env.maker, places_settings(), now=datetime.now(UTC))
        assert out["runs_deleted"] == 1 and out["runs_abandoned"] == 1
        assert await env.sql("SELECT client_id, status, error FROM places.suggestion_runs") == [
            ("stuck", "failed", "abandoned")
        ]


async def test_export_and_delete_all_touch_only_your_rows(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        pa = await _place(env, "a", "p", "A's")
        await _place(env, "b", "p", "B's")
        t = await _trip(env, "a", "t")
        await _stop(env, "a", t["id"], "s", pa["id"])
        r = await env.get("a", f"{P}/export")
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
        assert r.headers["cache-control"] == "no-store"
        data = r.json()
        assert data["format"] == "aureon-places-export"
        assert [x["name"] for x in data["tables"]["places"]] == ["A's"]
        assert (
            len(data["tables"]["trip_stops"]) == 1 and data["tables"]["trips"][0]["id"] == t["id"]
        )
        audit = await env.sql(
            "SELECT details::text FROM audit.audit_events WHERE event_type = 'places_exported'"
        )
        assert audit and "A's" not in audit[0][0]
        bad = await env.send("a", "DELETE", f"{P}/data", json={"confirm": "yes"})
        assert bad.status_code == 422
        r = await _ok(
            await env.send("a", "DELETE", f"{P}/data", json={"confirm": "delete all my places"})
        )
        assert (
            r["deleted"]["places"] == 1
            and r["deleted"]["trips"] == 1
            and r["deleted"]["trip_stops"] == 1
        )
        assert (await _ok(await env.get("a", P)))["total"] == 0
        assert (await _ok(await env.get("b", P)))["total"] == 1
        _places(**{"PLACES_EXPORT_PER_HOUR": 1})
        r = await env.get("a", f"{P}/export")
        assert r.status_code == 429 and r.headers["retry-after"]


async def test_moving_a_stop_to_another_day_clears_its_time(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        p = await _place(env, "a", "p", "Temple")
        t = await _trip(env, "a", "t")
        x = await _stop(env, "a", t["id"], "s", p["id"], day=D0.isoformat(), time="09:30")
        day1 = (D0 + timedelta(days=1)).isoformat()
        moved = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{T}/{t['id']}/destinations/{x['id']}",
                json={"version": 1, "day": day1},
            )
        )
        assert moved["day"] == day1 and moved["time"] is None
        kept = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{T}/{t['id']}/destinations/{x['id']}",
                json={"version": 2, "day": D0.isoformat(), "time": "15:00"},
            )
        )
        assert kept["time"] == "15:00"
        detail = await _ok(await env.get("a", f"{T}/{t['id']}"))
        out = await _ok(
            await env.send(
                "a",
                "PUT",
                f"{T}/{t['id']}/schedule",
                json={
                    "version": detail["version"],
                    "stops": [{"id": x["id"], "day": None, "position": 0}],
                },
            )
        )
        assert out["stops"][0]["day"] is None and out["stops"][0]["time"] is None
