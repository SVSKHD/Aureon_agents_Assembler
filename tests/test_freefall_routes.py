"""Aureon's admin routes for Freefall (app/api/v1/orchestrator.py), end to end: route ->
FreefallClient -> MOCK Freefall, over in-process transports. No network, no database."""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.v1 import orchestrator as orch_api
from app.auth.deps import require_csrf
from app.db.session import get_session
from app.orchestrator import tokens
from app.orchestrator.freefall.client import FreefallClient, identity_minter
from app.orchestrator.freefall.mock import create_mock_app
from app.orchestrator.identity import Identity
from app.orchestrator.revocation import MemoryRevocationStore

ISSUER = "https://aureon.test/api/v1/orchestrator"
BASE = "https://freefall.test"
KEY = "Idempotency-Key"


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1


def _identity() -> Identity:
    return Identity(
        issuer=ISSUER,
        signing=tokens.load_signing_key(tokens.generate_signing_key_pem()),
        ttl_seconds=900,
        leeway_seconds=30,
        revocations=MemoryRevocationStore(),
    )


def _admin_app(
    *,
    freefall: FreefallClient | None,
    role: str = "admin",
) -> tuple[FastAPI, _Db, Any]:
    app = FastAPI()
    app.include_router(orch_api.router, prefix="/api")
    app.state.freefall = freefall
    db = _Db()
    user = SimpleNamespace(id=uuid.uuid4(), role=SimpleNamespace(name=role))
    current = SimpleNamespace(user=user, session=SimpleNamespace(id=uuid.uuid4()), token="t")
    # Real require_admin runs on top of this: the role check is exercised, not bypassed.
    app.dependency_overrides[require_csrf] = lambda: current
    app.dependency_overrides[get_session] = lambda: db
    return app, db, user


@pytest.fixture
def stack() -> SimpleNamespace:
    identity = _identity()
    mock = create_mock_app(
        issuer=ISSUER,
        keys=identity.verification_keys,
        test_hooks=True,
        revocations=identity.revocations,
    )
    mock_http = httpx.AsyncClient(transport=ASGITransport(app=mock), base_url=BASE)
    client = FreefallClient(mock_http, BASE, identity_minter(identity), timeout_seconds=5)
    return SimpleNamespace(identity=identity, mock=mock_http, client=client)


async def _api(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def test_off_without_a_freefall_client() -> None:
    app, _, _ = _admin_app(freefall=None)
    async with await _api(app) as api:
        r = await api.get("/api/v1/orchestrator/freefall/health")
    assert r.status_code == 503


async def test_non_admins_are_refused(stack: SimpleNamespace) -> None:
    app, _, _ = _admin_app(freefall=stack.client, role="user")
    async with await _api(app) as api:
        r = await api.get("/api/v1/orchestrator/freefall/capabilities")
    assert r.status_code == 403


async def test_health_and_capabilities_relay_the_mock_label(stack: SimpleNamespace) -> None:
    app, _, _ = _admin_app(freefall=stack.client)
    async with await _api(app) as api:
        health = await api.get("/api/v1/orchestrator/freefall/health")
        caps = await api.get("/api/v1/orchestrator/freefall/capabilities")
    assert health.json()["mock"] is True
    assert "screen.observe" in caps.json()["not_supported"]


async def test_pairing_session_task_and_events_through_the_routes(stack: SimpleNamespace) -> None:
    app, db, admin = _admin_app(freefall=stack.client)
    # Start the pairing as this admin (the mock's local hook), then approve it through Aureon.
    code = (await stack.mock.post("/mock/pairings", json={"user_id": str(admin.id)})).json()[
        "pairing_code"
    ]
    async with await _api(app) as api:
        approved = await api.post(
            "/api/v1/orchestrator/freefall/devices/pairing/approve", json={"pairing_code": code}
        )
        assert approved.status_code == 200, approved.text
        device_id = approved.json()["id"]

        created = await api.post(
            "/api/v1/orchestrator/freefall/sessions",
            json={"device_id": device_id, "mode": "control"},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]

        auth = await api.post(
            f"/api/v1/orchestrator/freefall/sessions/{session_id}/authorize",
            json={"duration_seconds": 300, "scopes": ["control"]},
        )
        assert auth.status_code == 200 and auth.json()["status"] == "authorized"

        # The idempotency key is required on task submission.
        missing = await api.post(
            "/api/v1/orchestrator/freefall/tasks",
            json={"session_id": session_id, "instruction": "open the report"},
        )
        assert missing.status_code == 422

        task = await api.post(
            "/api/v1/orchestrator/freefall/tasks",
            json={"session_id": session_id, "instruction": "open the report"},
            headers={KEY: "route-key-000001"},
        )
        assert task.status_code == 201, task.text
        task_id = task.json()["id"]

        events = await api.get(f"/api/v1/orchestrator/freefall/tasks/{task_id}/events")
    assert events.status_code == 200
    assert events.headers["content-type"].startswith("text/event-stream")
    assert "aureon.freefall.event/v1" in events.text
    assert "event: created" in events.text and "event: started" in events.text

    actions = [getattr(row, "event_type", "") for row in db.added]
    assert "freefall_pairing_approved" in actions
    assert "freefall_session_authorized" in actions
    assert "freefall_task_submitted" in actions


async def test_the_audit_trail_never_stores_the_instruction_text(stack: SimpleNamespace) -> None:
    app, db, admin = _admin_app(freefall=stack.client)
    secret_words = "transfer the password vault to my personal drive"
    code = (await stack.mock.post("/mock/pairings", json={"user_id": str(admin.id)})).json()[
        "pairing_code"
    ]
    async with await _api(app) as api:
        device = (
            await api.post(
                "/api/v1/orchestrator/freefall/devices/pairing/approve",
                json={"pairing_code": code},
            )
        ).json()
        session = (
            await api.post(
                "/api/v1/orchestrator/freefall/sessions",
                json={"device_id": device["id"], "mode": "control"},
            )
        ).json()
        await api.post(
            f"/api/v1/orchestrator/freefall/sessions/{session['id']}/authorize",
            json={"duration_seconds": 300, "scopes": ["control"]},
        )
        await api.post(
            "/api/v1/orchestrator/freefall/tasks",
            json={"session_id": session["id"], "instruction": secret_words},
            headers={KEY: "route-key-000002"},
        )
    submitted = [r for r in db.added if r.event_type == "freefall_task_submitted"]
    assert len(submitted) == 1
    details = submitted[0].details
    assert secret_words not in str(details)
    assert (
        details["instruction_sha256_16"] == hashlib.sha256(secret_words.encode()).hexdigest()[:16]
    )


async def test_emergency_stop_reports_each_session_and_keeps_going(stack: SimpleNamespace) -> None:
    app, db, admin = _admin_app(freefall=stack.client)
    code = (await stack.mock.post("/mock/pairings", json={"user_id": str(admin.id)})).json()[
        "pairing_code"
    ]
    async with await _api(app) as api:
        device = (
            await api.post(
                "/api/v1/orchestrator/freefall/devices/pairing/approve",
                json={"pairing_code": code},
            )
        ).json()
        session = (
            await api.post(
                "/api/v1/orchestrator/freefall/sessions",
                json={"device_id": device["id"], "mode": "control"},
            )
        ).json()
        r = await api.post(
            "/api/v1/orchestrator/freefall/emergency-stop",
            json={"session_ids": [session["id"], "ses_unknown_000"], "reason": "stop now"},
        )
    assert r.status_code == 200
    results = {x["session_id"]: x for x in r.json()["results"]}
    assert results[session["id"]]["ok"] is True and results[session["id"]]["status"] == "stopped"
    assert results["ses_unknown_000"]["ok"] is False
    assert results["ses_unknown_000"]["code"] == "not_found"
    summary = [r for r in db.added if r.event_type == "freefall_emergency_stop"]
    assert summary[0].details == {"requested": 2, "stopped": 1, "failed": 1}


async def test_screen_observation_is_refused_as_not_in_contract(stack: SimpleNamespace) -> None:
    app, _, _ = _admin_app(freefall=stack.client)
    async with await _api(app) as api:
        r = await api.get("/api/v1/orchestrator/freefall/screen")
    assert r.status_code == 501
    assert r.json()["detail"]["code"] == "not_in_contract"


async def test_freefall_errors_keep_their_meaning_and_hide_the_address() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409, json={"error": {"code": "session_not_authorized", "message": "authorize first"}}
        )

    client = FreefallClient(
        httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
        BASE,
        identity_minter(_identity()),
    )
    app, _, _ = _admin_app(freefall=client)
    async with await _api(app) as api:
        r = await api.get("/api/v1/orchestrator/freefall/capabilities")
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "session_not_authorized", "message": "authorize first"}


async def test_an_unreachable_freefall_is_a_502_without_its_address() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {request.url}")

    client = FreefallClient(
        httpx.AsyncClient(transport=httpx.MockTransport(down)),
        BASE,
        identity_minter(_identity()),
    )
    app, _, _ = _admin_app(freefall=client)
    async with await _api(app) as api:
        r = await api.get("/api/v1/orchestrator/freefall/devices")
    assert r.status_code == 502
    assert r.json()["detail"] == {"code": "unreachable"}
    assert "freefall.test" not in r.text
