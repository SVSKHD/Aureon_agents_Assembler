"""Aureon-issued agent tokens: issuance, verification, revocation, replay and the HTTP routes.

No network and no database: the memory revocation store stands in for Redis, and the routes are
exercised with dependency overrides for the signed-in user and the DB session.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.v1 import orchestrator as orch_api
from app.auth.deps import require_csrf
from app.core.config import Settings
from app.db.session import get_session
from app.orchestrator import tokens
from app.orchestrator.identity import Identity, build_identity
from app.orchestrator.revocation import MemoryRevocationStore
from app.orchestrator.scopes import SCOPES, scopes_for_role

ISSUER = "https://aureon.test/api/v1/orchestrator"
KEY_PEM = tokens.generate_signing_key_pem()


def _identity() -> Identity:
    signing = tokens.load_signing_key(KEY_PEM)
    return Identity(
        issuer=ISSUER,
        signing=signing,
        ttl_seconds=900,
        leeway_seconds=30,
        revocations=MemoryRevocationStore(),
    )


def _mint(identity: Identity, **kw: Any) -> tuple[str, tokens.Principal]:
    args: dict[str, Any] = {
        "issuer": ISSUER,
        "subject": "user:abc",
        "audience": "freefall",
        "scopes": ["freefall:read"],
        "ttl_seconds": 300,
    }
    args.update(kw)
    return tokens.issue(identity.signing, **args)


async def _verify(identity: Identity, token: str, audience: str = "freefall") -> tokens.Principal:
    return await tokens.verify(
        token,
        keys=identity.verification_keys,
        issuer=ISSUER,
        audience=audience,
        revocations=identity.revocations,
    )


# --- key handling and the JWKS contract --------------------------------------------------------


def test_jwks_publishes_only_the_public_key() -> None:
    identity = _identity()
    doc = identity.jwks
    assert set(doc) == {"keys"}
    (jwk,) = doc["keys"]
    assert jwk == {
        "kty": "OKP",
        "crv": "Ed25519",
        "kid": identity.signing.kid,
        "use": "sig",
        "alg": "EdDSA",
        "x": jwk["x"],
    }
    raw = base64.urlsafe_b64decode(jwk["x"] + "=" * (-len(jwk["x"]) % 4))
    assert len(raw) == 32
    assert "d" not in jwk  # no private scalar in the public document
    assert "PRIVATE" not in json.dumps(doc)


def test_load_signing_key_refuses_non_ed25519_keys() -> None:
    rsa_pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(ValueError, match="Ed25519"):
        tokens.load_signing_key(rsa_pem.decode())


def test_load_signing_key_refuses_encrypted_or_garbage_input() -> None:
    with pytest.raises(ValueError):
        tokens.load_signing_key("not a key")


def test_kid_is_stable_for_the_same_key() -> None:
    assert tokens.load_signing_key(KEY_PEM).kid == tokens.load_signing_key(KEY_PEM).kid


# --- issuance ----------------------------------------------------------------------------------


def test_issued_token_has_the_contract_claims() -> None:
    identity = _identity()
    token, principal = _mint(identity, device_id="dev-1", session_id="s-1")
    header = jwt.get_unverified_header(token)
    assert header == {"alg": "EdDSA", "typ": "JWT", "kid": identity.signing.kid}
    claims = jwt.decode(token, identity.signing.public, algorithms=["EdDSA"], audience="freefall")
    assert claims["iss"] == ISSUER
    assert claims["sub"] == "user:abc"
    assert claims["aud"] == "freefall"
    assert claims["scope"] == "freefall:read"
    assert claims["typ"] == "access"
    assert claims["exp"] - claims["iat"] == 300
    assert claims["nbf"] == claims["iat"]
    assert claims["dev"] == "dev-1" and claims["sid"] == "s-1"
    assert principal.jti == claims["jti"]


def test_each_token_gets_a_fresh_jti() -> None:
    identity = _identity()
    _, a = _mint(identity)
    _, b = _mint(identity)
    assert a.jti != b.jti


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"subject": ""}, "invalid_subject"),
        ({"subject": "has space"}, "invalid_subject"),
        ({"subject": "x" * 129}, "invalid_subject"),
        ({"audience": "email"}, "invalid_audience"),
        ({"scopes": []}, "no_scopes"),
        ({"scopes": ["root:everything"]}, "unknown_scope"),
        ({"ttl_seconds": 0}, "invalid_ttl"),
        ({"ttl_seconds": 3601}, "invalid_ttl"),
        ({"device_id": ""}, "invalid_device"),
    ],
)
def test_issue_refuses_bad_requests(kw: dict[str, Any], code: str) -> None:
    with pytest.raises(tokens.TokenError) as exc:
        _mint(_identity(), **kw)
    assert exc.value.code == code


def test_scope_catalogue_matches_the_roles() -> None:
    assert scopes_for_role("admin") == frozenset(SCOPES)
    assert scopes_for_role("user") == frozenset({"agents:read"})
    assert scopes_for_role("anything-else") == frozenset({"agents:read"})


# --- verification ------------------------------------------------------------------------------


async def test_valid_token_verifies() -> None:
    identity = _identity()
    token, minted = _mint(identity)
    principal = await _verify(identity, token)
    assert principal.subject == "user:abc"
    assert principal.scopes == frozenset({"freefall:read"})
    assert principal.jti == minted.jti


async def test_wrong_audience_is_refused() -> None:
    identity = _identity()
    token, _ = _mint(identity, audience="aureon")
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token, audience="freefall")
    assert exc.value.code == "wrong_audience"


async def test_wrong_issuer_is_refused() -> None:
    identity = _identity()
    token, _ = _mint(identity)
    with pytest.raises(tokens.TokenError) as exc:
        await tokens.verify(
            token,
            keys=identity.verification_keys,
            issuer="https://evil.example",
            audience="freefall",
            revocations=identity.revocations,
        )
    assert exc.value.code == "wrong_issuer"


async def test_expired_token_is_refused_beyond_leeway() -> None:
    identity = _identity()
    old = datetime.now(UTC) - timedelta(seconds=600)
    token, _ = _mint(identity, now=old, ttl_seconds=60)
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "expired"


async def test_tampered_payload_fails_the_signature() -> None:
    identity = _identity()
    token, _ = _mint(identity)
    head, payload, sig = token.split(".")
    forged = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    forged["scope"] = "freefall:emergency_stop"
    new_payload = base64.urlsafe_b64encode(json.dumps(forged).encode()).rstrip(b"=").decode()
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, f"{head}.{new_payload}.{sig}")
    assert exc.value.code == "invalid_signature"


async def test_alg_none_and_hmac_tokens_are_refused() -> None:
    identity = _identity()
    claims = {
        "iss": ISSUER,
        "sub": "user:abc",
        "aud": "freefall",
        "scope": "freefall:read",
        "typ": "access",
        "iat": int(time.time()),
        "nbf": int(time.time()),
        "exp": int(time.time()) + 60,
        "jti": "x",
    }
    unsigned = jwt.encode(claims, key=None, algorithm="none")
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, unsigned)
    assert exc.value.code == "bad_algorithm"

    hs = jwt.encode(claims, "secret-secret-secret-secret-secret-1234", algorithm="HS256")
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, hs)
    assert exc.value.code == "bad_algorithm"


async def test_unknown_key_id_is_refused() -> None:
    identity = _identity()
    other = tokens.load_signing_key(tokens.generate_signing_key_pem())
    token, _ = tokens.issue(
        other,
        issuer=ISSUER,
        subject="user:abc",
        audience="freefall",
        scopes=["freefall:read"],
        ttl_seconds=60,
    )
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "unknown_key"


async def test_token_signed_by_a_foreign_key_with_our_kid_is_refused() -> None:
    identity = _identity()
    foreign = ed25519.Ed25519PrivateKey.generate()
    claims = {
        "iss": ISSUER,
        "sub": "user:abc",
        "aud": "freefall",
        "scope": "freefall:read",
        "typ": "access",
        "iat": int(time.time()),
        "nbf": int(time.time()),
        "exp": int(time.time()) + 60,
        "jti": "forged",
    }
    token = jwt.encode(claims, foreign, algorithm="EdDSA", headers={"kid": identity.signing.kid})
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "invalid_signature"


async def test_missing_required_claim_is_malformed() -> None:
    identity = _identity()
    claims = {"iss": ISSUER, "aud": "freefall", "typ": "access", "scope": "freefall:read"}
    token = jwt.encode(
        claims,
        identity.signing.private,
        algorithm="EdDSA",
        headers={"kid": identity.signing.kid},
    )
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "malformed"


async def test_refresh_style_type_is_refused() -> None:
    identity = _identity()
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "user:abc",
        "aud": "freefall",
        "scope": "freefall:read",
        "typ": "refresh",
        "iat": now,
        "nbf": now,
        "exp": now + 60,
        "jti": "r1",
    }
    token = jwt.encode(
        claims, identity.signing.private, algorithm="EdDSA", headers={"kid": identity.signing.kid}
    )
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "wrong_type"


async def test_token_with_an_unknown_scope_is_refused() -> None:
    identity = _identity()
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "user:abc",
        "aud": "freefall",
        "scope": "freefall:read root:all",
        "typ": "access",
        "iat": now,
        "nbf": now,
        "exp": now + 60,
        "jti": "s1",
    }
    token = jwt.encode(
        claims, identity.signing.private, algorithm="EdDSA", headers={"kid": identity.signing.kid}
    )
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "unknown_scope"


# --- revocation and replay ----------------------------------------------------------------------


async def test_revoked_jti_is_refused() -> None:
    identity = _identity()
    token, minted = _mint(identity)
    await identity.revocations.revoke_token(minted.jti, minted.expires_at)
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token)
    assert exc.value.code == "revoked"


async def test_subject_cutoff_revokes_tokens_issued_at_or_before_it() -> None:
    identity = _identity()
    now = int(time.time())
    old_token, _ = _mint(identity, now=datetime.fromtimestamp(now - 5, UTC))
    await identity.revocations.revoke_subject("user:abc", now)
    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, old_token)
    assert exc.value.code == "revoked"

    later_token, _ = _mint(identity, now=datetime.fromtimestamp(now + 2, UTC))
    principal = await _verify(identity, later_token)
    assert principal.subject == "user:abc"


async def test_subject_cutoff_does_not_touch_other_subjects() -> None:
    identity = _identity()
    await identity.revocations.revoke_subject("user:someone-else", int(time.time()) + 100)
    token, _ = _mint(identity)
    assert (await _verify(identity, token)).subject == "user:abc"


class _BrokenStore(MemoryRevocationStore):
    async def is_token_revoked(self, jti: str) -> bool:
        raise ConnectionError("redis down")


async def test_revocation_store_failure_fails_closed() -> None:
    identity = _identity()
    token, _ = _mint(identity)
    with pytest.raises(tokens.TokenError) as exc:
        await tokens.verify(
            token,
            keys=identity.verification_keys,
            issuer=ISSUER,
            audience="freefall",
            revocations=_BrokenStore(),
        )
    assert exc.value.code == "revocation_unavailable"


async def test_consume_once_is_a_replay_guard() -> None:
    store = MemoryRevocationStore()
    assert await store.consume_once("pair", "nonce-1", 60) is True
    assert await store.consume_once("pair", "nonce-1", 60) is False
    assert await store.consume_once("pair", "nonce-2", 60) is True
    assert await store.consume_once("other", "nonce-1", 60) is True


# --- settings and startup wiring ----------------------------------------------------------------


def test_identity_is_off_without_a_key(settings: Settings) -> None:
    assert build_identity(settings, None) is None


def test_identity_builds_from_settings(settings: Settings) -> None:
    s = settings.model_copy(
        update={"ORCH_SIGNING_KEY": SecretStr(KEY_PEM), "ORCH_TOKEN_ISSUER": ISSUER + "/"}
    )
    identity = build_identity(s, None)
    assert identity is not None
    assert identity.issuer == ISSUER  # trailing slash trimmed so the claim matches exactly


def test_settings_refuse_a_key_without_an_issuer() -> None:
    with pytest.raises(ValueError, match="ORCH_TOKEN_ISSUER"):
        Settings(
            ENV="test",
            DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/none",
            SECRET_KEY="t" * 40,
            ORCH_SIGNING_KEY=SecretStr(KEY_PEM),
            ORCH_TOKEN_ISSUER="",
        )


# --- HTTP routes ---------------------------------------------------------------------------------


class _FakeDb:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1


def _user(role: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=SimpleNamespace(name=role))


def _route_app(identity: Identity | None, role: str = "user") -> tuple[FastAPI, _FakeDb, Any]:
    app = FastAPI()
    app.include_router(orch_api.router, prefix="/api")
    app.state.identity = identity
    db = _FakeDb()
    user = _user(role)
    current = SimpleNamespace(user=user, session=SimpleNamespace(id=uuid.uuid4()), token="t")
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[require_csrf] = lambda: current
    return app, db, user


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def test_jwks_route_is_public_and_empty_when_off() -> None:
    app, _, _ = _route_app(None)
    async with await _client(app) as c:
        r = await c.get("/api/v1/orchestrator/jwks")
    assert r.status_code == 200
    assert r.json() == {"keys": []}


async def test_jwks_route_serves_the_public_key() -> None:
    identity = _identity()
    app, _, _ = _route_app(identity)
    async with await _client(app) as c:
        r = await c.get("/api/v1/orchestrator/jwks")
    assert r.json() == identity.jwks


async def test_minting_is_off_without_a_key() -> None:
    app, _, _ = _route_app(None)
    async with await _client(app) as c:
        r = await c.post(
            "/api/v1/orchestrator/tokens",
            json={"audience": "freefall", "scopes": ["freefall:read"]},
        )
    assert r.status_code == 503


async def test_user_gets_a_token_with_only_their_role_scopes_and_it_is_audited() -> None:
    identity = _identity()
    app, db, user = _route_app(identity, role="user")
    async with await _client(app) as c:
        ok = await c.post(
            "/api/v1/orchestrator/tokens", json={"audience": "aureon", "scopes": ["agents:read"]}
        )
        assert ok.status_code == 201
        body = ok.json()
        assert body["token_type"] == "Bearer" and body["expires_in"] == identity.ttl_seconds
        assert ok.headers["cache-control"] == "no-store"

        denied = await c.post(
            "/api/v1/orchestrator/tokens",
            json={"audience": "freefall", "scopes": ["freefall:emergency_stop"]},
        )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "scope_not_allowed"

    principal = await _verify(identity, body["access_token"], audience="aureon")
    assert principal.subject == f"user:{user.id}"
    assert db.commits == 1
    events = [r for r in db.added if r.event_type == "orchestrator_token_issued"]
    assert len(events) == 1
    assert "access_token" not in events[0].details  # the audit row never holds the token
    assert events[0].details["jti"] == body["jti"]


async def test_admin_may_request_any_scope() -> None:
    identity = _identity()
    app, _, _ = _route_app(identity, role="admin")
    async with await _client(app) as c:
        r = await c.post(
            "/api/v1/orchestrator/tokens",
            json={"audience": "freefall", "scopes": sorted(SCOPES), "device_id": "dev-7"},
        )
    assert r.status_code == 201
    assert r.json()["audience"] == "freefall"


async def test_unknown_request_fields_are_rejected() -> None:
    app, _, _ = _route_app(_identity(), role="admin")
    async with await _client(app) as c:
        r = await c.post(
            "/api/v1/orchestrator/tokens",
            json={"audience": "freefall", "scopes": ["freefall:read"], "sub": "user:other"},
        )
    assert r.status_code == 422


async def test_whoami_accepts_a_good_token_and_refuses_the_rest() -> None:
    identity = _identity()
    app, _, _ = _route_app(identity, role="admin")
    token, _ = _mint(identity, audience="aureon", scopes=["agents:read"])
    async with await _client(app) as c:
        ok = await c.get(
            "/api/v1/orchestrator/whoami", headers={"Authorization": f"Bearer {token}"}
        )
        wrong_aud, _ = _mint(identity, audience="freefall", scopes=["freefall:read"])
        bad = await c.get(
            "/api/v1/orchestrator/whoami", headers={"Authorization": f"Bearer {wrong_aud}"}
        )
        none = await c.get("/api/v1/orchestrator/whoami")
    assert ok.status_code == 200
    assert ok.json()["scope"] == ["agents:read"]
    assert bad.status_code == 401 and bad.json()["detail"]["code"] == "wrong_audience"
    assert none.status_code == 401


async def test_revoke_by_jti_needs_admin_and_then_the_token_stops_working() -> None:
    identity = _identity()
    token, minted = _mint(identity, audience="aureon", scopes=["agents:read"])

    app_user, _, _ = _route_app(identity, role="user")
    async with await _client(app_user) as c:
        refused = await c.post("/api/v1/orchestrator/tokens/revoke", json={"jti": minted.jti})
    assert refused.status_code == 403

    app_admin, db, _ = _route_app(identity, role="admin")
    async with await _client(app_admin) as c:
        done = await c.post("/api/v1/orchestrator/tokens/revoke", json={"jti": minted.jti})
    assert done.status_code == 204
    assert any(r.event_type == "orchestrator_token_revoked" for r in db.added)

    with pytest.raises(tokens.TokenError) as exc:
        await _verify(identity, token, audience="aureon")
    assert exc.value.code == "revoked"


async def test_user_may_revoke_their_own_subject_only() -> None:
    identity = _identity()
    app, _, user = _route_app(identity, role="user")
    async with await _client(app) as c:
        mine = await c.post(
            "/api/v1/orchestrator/tokens/revoke", json={"subject": f"user:{user.id}"}
        )
        theirs = await c.post("/api/v1/orchestrator/tokens/revoke", json={"subject": "user:other"})
        both = await c.post(
            "/api/v1/orchestrator/tokens/revoke", json={"jti": "a", "subject": "user:x"}
        )
    assert mine.status_code == 204
    assert theirs.status_code == 403
    assert both.status_code == 422


def test_bogus_pem_text_is_a_value_error_not_a_crash() -> None:
    with pytest.raises(ValueError):
        tokens.load_signing_key("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")


def test_public_key_fingerprint_is_24_hex_characters() -> None:
    kid = tokens.load_signing_key(KEY_PEM).kid
    assert len(kid) == 24 and all(c in "0123456789abcdef" for c in kid)


def test_ttl_default_is_inside_the_contract_bounds(settings: Settings) -> None:
    assert 60 <= settings.ORCH_ACCESS_TOKEN_TTL_SECONDS <= tokens.MAX_TOKEN_LIFETIME_SECONDS
