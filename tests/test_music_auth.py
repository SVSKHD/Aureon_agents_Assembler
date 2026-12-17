"""Music API keys and scopes without a database (app/music/auth.py, docs/46-music.md)."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core.config import Settings
from app.music import auth
from app.music.contracts import Viewer
from app.music.scopes import ALL_SCOPES, CONSUMER_SCOPES
from app.orchestrator import scopes as orch_scopes
from app.orchestrator.tokens import Principal


def _request(headers: dict[str, str] | None = None) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/music/health",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("203.0.113.9", 1234),
        "query_string": b"",
    }
    return Request(scope)


def test_generated_key_format_and_hash() -> None:
    full, prefix, digest = auth.generate_key()
    assert auth.KEY_RE.match(full)
    assert full.startswith(prefix + "_") and prefix.startswith("amk_") and len(prefix) == 12
    assert prefix[4:].isalnum() and prefix[4:] == prefix[4:].lower()
    assert len(full.split("_", 2)[2]) == 43  # token_urlsafe(32) = 256 bits
    assert digest == hashlib.sha256(full.encode()).hexdigest() == auth.hash_key(full)
    assert full not in digest


def test_keys_are_unique() -> None:
    keys = [auth.generate_key() for _ in range(200)]
    assert len({k[0] for k in keys}) == 200
    assert len({k[1] for k in keys}) == 200
    assert len({k[2] for k in keys}) == 200


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "amk_",
        "amk_ABCDEFGH_" + "a" * 43,
        "amk_abcdefgh_" + "a" * 42,
        "xyz_abcdefgh_" + "a" * 43,
    ],
)
def test_malformed_keys_do_not_match(bad: str) -> None:
    assert not auth.KEY_RE.match(bad)


def test_effective_scopes_is_the_intersection() -> None:
    got = auth.effective_scopes(
        ["music:read", "music:render", "music:admin", "bogus"], ["music:read", "music:render"]
    )
    assert got == frozenset({"music:read", "music:render"})
    assert auth.effective_scopes(["music:read"], []) == frozenset()


def test_orchestrator_admins_can_mint_music_scopes_users_cannot() -> None:
    assert ALL_SCOPES <= orch_scopes.ADMIN_SCOPES
    assert orch_scopes.USER_SCOPES == frozenset({"agents:read"})


def _principal(scopes: set[str], sub: str = "user:" + str(uuid.UUID(int=7))) -> Principal:
    return Principal(sub, "aureon", frozenset(scopes), "jti", 0, 1)


def test_orchestrator_token_maps_to_viewer() -> None:
    assert auth.viewer_from_principal(_principal({"agents:read"})) is None
    v = auth.viewer_from_principal(_principal({"agents:read", "music:read"}))
    assert v is not None and v.client_id is None and v.scopes == frozenset({"music:read"})
    assert not v.is_admin
    admin = auth.viewer_from_principal(_principal({"music:admin"}))
    assert admin is not None and admin.is_admin and admin.user_id == uuid.UUID(int=7)
    # music:admin needs a user subject
    assert auth.viewer_from_principal(_principal({"music:admin"}, sub="svc:freefall")) is None


async def test_require_refuses_missing_scope() -> None:
    dep = auth.require("music:render")
    v = Viewer(uuid.uuid4(), "aquakart", frozenset({"music:read"}))
    with pytest.raises(HTTPException) as exc:
        await dep(v)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "insufficient_scope"  # type: ignore[index]
    assert exc.value.detail["required"] == "music:render"  # type: ignore[index]
    ok = Viewer(uuid.uuid4(), "aquakart", frozenset(CONSUMER_SCOPES))
    assert await dep(ok) is ok
    admin = Viewer(None, None, frozenset({"music:admin"}), uuid.uuid4())
    assert await dep(admin) is admin


def test_require_rejects_unknown_scope() -> None:
    with pytest.raises(ValueError, match="unknown music scope"):
        auth.require("music:everything")


async def test_disabled_service_is_503_before_any_lookup(settings: Settings) -> None:
    off = settings.model_copy(update={"MUSIC_ENABLED": False})
    with pytest.raises(HTTPException) as exc:
        await auth.music_key(_request({"authorization": "Bearer x"}), off, None)  # type: ignore[arg-type]
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "music_disabled"  # type: ignore[index]


def test_audit_requires_music_prefix() -> None:
    with pytest.raises(ValueError, match="music_"):
        auth.audit(None, _request(), None, "track_uploaded")  # type: ignore[arg-type]


def test_audit_never_records_the_key() -> None:
    rows: list[Any] = []

    class FakeDb:
        def add(self, row: Any) -> None:
            rows.append(row)

    req = _request()
    req.state.music_key_prefix = "amk_abcdefgh"
    v = Viewer(uuid.uuid4(), "aquakart", frozenset({"music:upload"}))
    auth.audit(FakeDb(), req, v, "music_track_uploaded", track_id=uuid.UUID(int=1))  # type: ignore[arg-type]
    (row,) = rows
    assert row.event_type == "music_track_uploaded"
    assert row.details["client"] == "aquakart"
    assert row.details["key_prefix"] == "amk_abcdefgh"
    assert row.details["track_id"] == str(uuid.UUID(int=1))
    assert row.ip == "203.0.113.9"
