"""Freefall adapter contract tests (docs/43).

The real FreefallClient talks to the MOCK Freefall over an in-process ASGI transport, so every
request goes through Aureon's real token minting and the mock's real verification. Nothing here
is production connectivity: the mock is labelled as a mock in every response it sends.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

from app.orchestrator import tokens
from app.orchestrator.freefall.client import (
    EVENT_SCHEMA,
    FreefallClient,
    FreefallError,
    TaskEvent,
    identity_minter,
    parse_sse,
)
from app.orchestrator.freefall.mock import create_mock_app
from app.orchestrator.identity import Identity
from app.orchestrator.revocation import MemoryRevocationStore

ISSUER = "https://aureon.test/api/v1/orchestrator"
BASE = "https://freefall.test"


def _identity() -> Identity:
    return Identity(
        issuer=ISSUER,
        signing=tokens.load_signing_key(tokens.generate_signing_key_pem()),
        ttl_seconds=900,
        leeway_seconds=30,
        revocations=MemoryRevocationStore(),
    )


@dataclass
class World:
    identity: Identity
    mock: Any
    http: httpx.AsyncClient
    client: FreefallClient


@pytest.fixture
def world() -> World:
    identity = _identity()
    # A shared revocation store: what Aureon revokes, the mock refuses.
    mock = create_mock_app(
        issuer=ISSUER,
        keys=identity.verification_keys,
        test_hooks=True,
        revocations=identity.revocations,
    )
    http = httpx.AsyncClient(transport=ASGITransport(app=mock), base_url=BASE)
    client = FreefallClient(http, BASE, identity_minter(identity), timeout_seconds=5)
    return World(identity, mock, http, client)


def _uid() -> str:
    return str(uuid.uuid4())


async def _pair(w: World, user: str) -> dict[str, Any]:
    start = await w.http.post("/mock/pairings", json={"user_id": user, "device_name": "office-pc"})
    code = start.json()["pairing_code"]
    return await w.client.approve_pairing(code, user_id=user, on_behalf_of=user)


async def _authorized_session(
    w: World, user: str, *, mode: str = "control", scopes: list[str] | None = None
) -> dict[str, Any]:
    device = await _pair(w, user)
    session = await w.client.create_session(device["id"], mode=mode, on_behalf_of=user)
    return await w.client.authorize_session(
        session["id"], duration_seconds=600, scopes=scopes or ["control"], on_behalf_of=user
    ) | {"device_id": device["id"]}


# --- health, discovery and the mock label


async def test_health_needs_no_token_and_says_it_is_a_mock(world: World) -> None:
    health = await world.client.health()
    assert health["status"] == "ok"
    assert health["mock"] is True


async def test_capabilities_list_what_is_implemented_and_what_is_not(world: World) -> None:
    caps = await world.client.capabilities()
    assert caps["mock"] is True
    assert "task.events" in caps["capabilities"]
    # Screen observation is not in the proposed contract: it must be reported unsupported.
    assert "screen.observe" in caps["not_supported"]
    assert "screen.observe" not in caps["capabilities"]


def test_the_client_has_no_screen_observation_method() -> None:
    assert not hasattr(FreefallClient, "observe_screen")
    assert not hasattr(FreefallClient, "screen")


def test_base_url_must_be_http_or_https() -> None:
    with pytest.raises(ValueError):
        FreefallClient(httpx.AsyncClient(), "ftp://freefall", identity_minter(_identity()))


# --- devices and pairing


async def test_pairing_is_single_use_and_lists_only_for_the_owner(world: World) -> None:
    alice, bob = _uid(), _uid()
    start = await world.http.post("/mock/pairings", json={"user_id": alice})
    code = start.json()["pairing_code"]
    device = await world.client.approve_pairing(code, user_id=alice, on_behalf_of=alice)
    assert device["status"] == "paired"
    assert "owner" not in device  # ownership is internal, not echoed

    with pytest.raises(FreefallError) as again:
        await world.client.approve_pairing(code, user_id=alice, on_behalf_of=alice)
    assert again.value.code == "pairing_not_found" and again.value.status == 404

    mine = await world.client.list_devices(on_behalf_of=alice)
    theirs = await world.client.list_devices(on_behalf_of=bob)
    assert [d["id"] for d in mine["items"]] == [device["id"]]
    assert theirs["items"] == []


async def test_only_the_person_who_started_pairing_can_approve_it(world: World) -> None:
    alice, mallory = _uid(), _uid()
    code = (await world.http.post("/mock/pairings", json={"user_id": alice})).json()["pairing_code"]
    with pytest.raises(FreefallError) as exc:
        await world.client.approve_pairing(code, user_id=alice, on_behalf_of=mallory)
    assert exc.value.code == "not_owner" and exc.value.status == 403


async def test_revoking_a_device_stops_its_sessions(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice)
    await world.client.revoke_device(session["device_id"], on_behalf_of=alice)
    refreshed = await world.client.get_session(session["id"], on_behalf_of=alice)
    assert refreshed["status"] == "stopped"
    assert refreshed["stop_reason"] == "device_revoked"


# --- sessions


async def test_session_needs_authorization_before_any_task(world: World) -> None:
    alice = _uid()
    device = await _pair(world, alice)
    session = await world.client.create_session(device["id"], mode="control", on_behalf_of=alice)
    with pytest.raises(FreefallError) as exc:
        await world.client.submit_task(
            session["id"],
            instruction="open notes",
            background=False,
            idempotency_key="k-0000001",
            on_behalf_of=alice,
        )
    assert exc.value.code == "session_not_authorized" and exc.value.status == 409


async def test_authorization_scopes_are_checked(world: World) -> None:
    alice = _uid()
    device = await _pair(world, alice)
    session = await world.client.create_session(device["id"], mode="control", on_behalf_of=alice)
    with pytest.raises(FreefallError) as exc:
        await world.client.authorize_session(
            session["id"], duration_seconds=600, scopes=["root"], on_behalf_of=alice
        )
    assert (await world.client.get_session(session["id"], on_behalf_of=alice))["status"] == (
        "created"
    )
    # Freefall (the mock here) refuses a scope it does not know, and the session stays unauthorized.
    assert exc.value.status == 422 and exc.value.code == "unknown_session_scope"


async def test_another_person_cannot_see_or_drive_a_session(world: World) -> None:
    alice, bob = _uid(), _uid()
    session = await _authorized_session(world, alice)
    with pytest.raises(FreefallError) as read:
        await world.client.get_session(session["id"], on_behalf_of=bob)
    assert read.value.code == "not_owner"
    with pytest.raises(FreefallError) as stop:
        await world.client.stop_session(session["id"], reason="x", on_behalf_of=bob)
    assert stop.value.code == "not_owner"


async def test_creating_a_session_on_someone_elses_device_is_refused(world: World) -> None:
    alice, bob = _uid(), _uid()
    device = await _pair(world, alice)
    with pytest.raises(FreefallError) as exc:
        await world.client.create_session(device["id"], mode="control", on_behalf_of=bob)
    assert exc.value.code == "not_owner"


async def test_stopping_a_session_is_idempotent(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice)
    first = await world.client.stop_session(session["id"], reason="done", on_behalf_of=alice)
    second = await world.client.stop_session(session["id"], reason="done", on_behalf_of=alice)
    assert first["status"] == second["status"] == "stopped"


# --- tasks, background execution and events ----------------------------------------------------


async def test_background_task_needs_the_background_scope(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice, mode="control", scopes=["control"])
    with pytest.raises(FreefallError) as exc:
        await world.client.submit_task(
            session["id"],
            instruction="sync folder",
            background=True,
            idempotency_key="bg-key-000001",
            on_behalf_of=alice,
        )
    assert exc.value.code == "mode_forbids_background" and exc.value.status == 409


async def test_task_lifecycle_submit_status_events_and_cancel(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice, mode="background", scopes=["background"])
    task = await world.client.submit_task(
        session["id"],
        instruction="sync folder",
        background=True,
        idempotency_key="bg-key-000002",
        on_behalf_of=alice,
    )
    assert task["status"] == "running"

    status = await world.client.get_task(task["id"], on_behalf_of=alice)
    assert status["status"] == "running"

    events = [e async for e in world.client.stream_task_events(task["id"], on_behalf_of=alice)]
    assert [e.type for e in events] == ["created", "started"]
    assert [e.seq for e in events] == [1, 2]

    cancelled = await world.client.cancel_task(task["id"], on_behalf_of=alice)
    assert cancelled["status"] == "cancelled"
    with pytest.raises(FreefallError) as again:
        await world.client.cancel_task(task["id"], on_behalf_of=alice)
    assert again.value.code == "already_finished"

    events = [e async for e in world.client.stream_task_events(task["id"], on_behalf_of=alice)]
    assert events[-1].type == "cancelled"


async def test_submit_is_idempotent_per_key(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice)
    first = await world.client.submit_task(
        session["id"],
        instruction="one",
        background=False,
        idempotency_key="same-key-0001",
        on_behalf_of=alice,
    )
    retry = await world.client.submit_task(
        session["id"],
        instruction="one",
        background=False,
        idempotency_key="same-key-0001",
        on_behalf_of=alice,
    )
    assert first["id"] == retry["id"]


async def test_task_status_is_private_to_its_owner(world: World) -> None:
    alice, bob = _uid(), _uid()
    session = await _authorized_session(world, alice)
    task = await world.client.submit_task(
        session["id"],
        instruction="x",
        background=False,
        idempotency_key="own-key-00001",
        on_behalf_of=alice,
    )
    with pytest.raises(FreefallError) as exc:
        await world.client.get_task(task["id"], on_behalf_of=bob)
    assert exc.value.code == "not_owner"


# --- local safety: the orchestrator cannot override it ----------------------------------------


async def test_a_device_locked_locally_refuses_everything_and_stops_its_sessions(
    world: World,
) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice)
    device_id = session["device_id"]
    await world.http.post(f"/mock/devices/{device_id}/local-lock", json={"locked": True})

    stopped = await world.client.get_session(session["id"], on_behalf_of=alice)
    assert stopped["status"] == "stopped" and stopped["stop_reason"] == "locked_locally"

    with pytest.raises(FreefallError) as new_session:
        await world.client.create_session(device_id, mode="control", on_behalf_of=alice)
    assert new_session.value.code == "device_locked_locally" and new_session.value.status == 423

    with pytest.raises(FreefallError) as authorize:
        await world.client.authorize_session(
            session["id"], duration_seconds=600, scopes=["control"], on_behalf_of=alice
        )
    assert authorize.value.code == "device_locked_locally"


async def test_the_orchestrator_cannot_unlock_a_device(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice)
    await world.http.post(f"/mock/devices/{session['device_id']}/local-lock", json={"locked": True})
    # Only the local hook unlocks. There is no orchestrator-side unlock operation at all.
    assert not hasattr(FreefallClient, "unlock_device")
    device = await world.client.list_devices(on_behalf_of=alice)
    assert device["items"][0]["local_lock"] is True


# --- emergency stop propagation -----------------------------------------------------------------


async def test_stopping_every_session_cancels_its_running_tasks(world: World) -> None:
    alice = _uid()
    first = await _authorized_session(world, alice)
    task = await world.client.submit_task(
        first["id"],
        instruction="long job",
        background=False,
        idempotency_key="stop-key-00001",
        on_behalf_of=alice,
    )
    await world.client.stop_session(first["id"], reason="emergency stop", on_behalf_of=alice)
    status = await world.client.get_task(task["id"], on_behalf_of=alice)
    assert status["status"] == "cancelled"


# --- token rules enforced by the mock


async def test_a_token_for_another_audience_is_refused(world: World) -> None:
    token, _ = tokens.issue(
        world.identity.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="aureon",
        scopes=["freefall:read"],
        ttl_seconds=60,
    )
    r = await world.http.get("/v1/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "wrong_audience"


async def test_a_token_with_the_wrong_scope_is_refused(world: World) -> None:
    token, _ = tokens.issue(
        world.identity.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="freefall",
        scopes=["agents:read"],
        ttl_seconds=60,
    )
    r = await world.http.get("/v1/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_scope"


async def test_an_expired_token_is_refused(world: World) -> None:
    old = datetime.now(UTC) - timedelta(hours=1)
    token, _ = tokens.issue(
        world.identity.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="freefall",
        scopes=["freefall:read"],
        ttl_seconds=60,
        now=old,
    )
    r = await world.http.get("/v1/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "expired"


async def test_a_revoked_token_is_refused_when_the_store_is_shared(world: World) -> None:
    token, principal = tokens.issue(
        world.identity.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="freefall",
        scopes=["freefall:read"],
        ttl_seconds=120,
    )
    await world.identity.revocations.revoke_token(principal.jti, principal.expires_at)
    r = await world.http.get("/v1/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "revoked"


async def test_a_write_token_cannot_be_replayed(world: World) -> None:
    alice = _uid()
    device = await _pair(world, alice)
    token, _ = tokens.issue(
        world.identity.signing,
        issuer=ISSUER,
        subject=f"user:{alice}",
        audience="freefall",
        scopes=["freefall:sessions:manage"],
        ttl_seconds=120,
        actor="svc:aureon-orchestrator",
    )
    headers = {"Authorization": f"Bearer {token}"}
    body = {"device_id": device["id"], "mode": "control"}
    first = await world.http.post("/v1/sessions", json=body, headers=headers)
    second = await world.http.post("/v1/sessions", json=body, headers=headers)
    assert first.status_code == 201
    assert second.status_code == 401 and second.json()["error"]["code"] == "replayed"


async def test_without_a_shared_store_a_revoked_token_lives_until_it_expires() -> None:
    """The documented limit: a verifier that does not share Aureon's revocation store only
    honours revocation through the token lifetime (120 s for Freefall tokens)."""
    identity = _identity()
    mock = create_mock_app(issuer=ISSUER, keys=identity.verification_keys)  # own store
    http = httpx.AsyncClient(transport=ASGITransport(app=mock), base_url=BASE)
    token, principal = tokens.issue(
        identity.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="freefall",
        scopes=["freefall:read"],
        ttl_seconds=120,
    )
    await identity.revocations.revoke_token(principal.jti, principal.expires_at)
    r = await http.get("/v1/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200  # not shared, so not seen: the window is the token lifetime


async def test_reads_may_reuse_a_token(world: World) -> None:
    token, _ = tokens.issue(
        world.identity.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="freefall",
        scopes=["freefall:read"],
        ttl_seconds=120,
    )
    headers = {"Authorization": f"Bearer {token}"}
    for _ in range(2):
        r = await world.http.get("/v1/devices", headers=headers)
        assert r.status_code == 200


async def test_acting_for_a_person_is_visible_in_the_token(world: World) -> None:
    alice = _uid()
    minter = identity_minter(world.identity)
    token = minter(frozenset({"freefall:read"}), f"user:{alice}")
    claims = tokens.jwt.decode(token, options={"verify_signature": False})
    assert claims["sub"] == f"user:{alice}"
    assert claims["act"] == {"sub": "svc:aureon-orchestrator"}
    assert claims["aud"] == "freefall"
    assert claims["exp"] - claims["iat"] == 120


async def test_the_mock_refuses_a_token_signed_by_another_key(world: World) -> None:
    other = _identity()
    token, _ = tokens.issue(
        other.signing,
        issuer=ISSUER,
        subject="svc:aureon-orchestrator",
        audience="freefall",
        scopes=["freefall:read"],
        ttl_seconds=60,
    )
    r = await world.http.get("/v1/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "unknown_key"


# --- client error handling


def _transport(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_an_unreachable_freefall_is_reported_without_its_address() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused by {request.url}")

    client = FreefallClient(_transport(down), BASE, identity_minter(_identity()))
    with pytest.raises(FreefallError) as exc:
        await client.health()
    assert exc.value.code == "unreachable"
    assert "freefall.test" not in str(exc.value)


async def test_a_timeout_is_its_own_code() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    client = FreefallClient(_transport(slow), BASE, identity_minter(_identity()))
    with pytest.raises(FreefallError) as exc:
        await client.health()
    assert exc.value.code == "timeout"


async def test_a_non_json_answer_is_bad_response() -> None:
    client = FreefallClient(
        _transport(lambda r: httpx.Response(200, text="<html>")),
        BASE,
        identity_minter(_identity()),
    )
    with pytest.raises(FreefallError) as exc:
        await client.health()
    assert exc.value.code == "bad_response"


async def test_a_json_array_is_not_accepted_as_an_object() -> None:
    client = FreefallClient(
        _transport(lambda r: httpx.Response(200, json=[1, 2])),
        BASE,
        identity_minter(_identity()),
    )
    with pytest.raises(FreefallError) as exc:
        await client.health()
    assert exc.value.code == "bad_response"


async def test_an_error_body_becomes_the_error_code() -> None:
    client = FreefallClient(
        _transport(
            lambda r: httpx.Response(
                409, json={"error": {"code": "session_not_authorized", "message": "authorize"}}
            )
        ),
        BASE,
        identity_minter(_identity()),
    )
    with pytest.raises(FreefallError) as exc:
        await client.health()
    assert (exc.value.code, exc.value.status) == ("session_not_authorized", 409)


@pytest.mark.parametrize("bad", ["", "a/b", "a?b", "a#b", " lead", "..", "."])
async def test_ids_that_could_change_the_path_are_refused_before_any_request(bad: str) -> None:
    def never(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("a request must not be sent for a bad id")

    client = FreefallClient(_transport(never), BASE, identity_minter(_identity()))
    with pytest.raises(FreefallError) as exc:
        await client.get_task(bad, on_behalf_of=None)
    assert exc.value.code == "invalid_id"


# --- SSE parsing


def test_sse_parser_reads_events_comments_and_multiline_data() -> None:
    lines = [
        ": keep-alive",
        "id: 1",
        "event: created",
        'data: {"seq": 1, "type": "created", "data": {}}',
        "",
        "event: started",
        'data: {"seq": 2,',
        'data:  "type": "started", "data": {}}',
        "",
    ]
    events = list(parse_sse(lines))
    assert [(e.seq, e.type) for e in events] == [(1, "created"), (2, "started")]


def test_sse_parser_refuses_a_non_json_event() -> None:
    with pytest.raises(FreefallError) as exc:
        list(parse_sse(["event: x", "data: not-json", ""]))
    assert exc.value.code == "bad_response"


def test_sse_parser_refuses_an_event_without_a_sequence_number() -> None:
    with pytest.raises(FreefallError) as exc:
        list(parse_sse(["event: x", 'data: {"type": "x"}', ""]))
    assert exc.value.code == "bad_response"


def test_task_event_has_the_aureon_schema() -> None:
    event = TaskEvent(seq=3, type="cancelled", data={"reason": "x"})
    assert event.as_dict() == {
        "schema": EVENT_SCHEMA,
        "seq": 3,
        "type": "cancelled",
        "data": {"reason": "x"},
    }


async def test_streamed_events_arrive_in_order(world: World) -> None:
    alice = _uid()
    session = await _authorized_session(world, alice)
    task = await world.client.submit_task(
        session["id"],
        instruction="x",
        background=False,
        idempotency_key="order-key-001",
        on_behalf_of=alice,
    )
    await world.http.post(f"/mock/tasks/{task['id']}/complete")

    collected: list[TaskEvent] = []
    stream: AsyncIterator[TaskEvent] = world.client.stream_task_events(
        task["id"], on_behalf_of=alice
    )
    async for event in stream:
        collected.append(event)
    assert [e.seq for e in collected] == sorted(e.seq for e in collected)
    assert collected[-1].type == "finished"
