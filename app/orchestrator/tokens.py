"""Aureon-issued access tokens: EdDSA JWTs with a JWKS (docs/41-identity-contract.md).

Issuance and verification are both here, so the contract is defined in one place:

- algorithm: EdDSA over Ed25519 only. `none`, HMAC and RSA are refused on verify.
- header: `kid` (a 24-hex-character fingerprint of the public key) and `typ: JWT`.
- claims: `iss` (the configured issuer URL), `sub` (who), `aud` (who must accept it), `scope`
  (space-separated, from app/orchestrator/scopes.py), `typ` = `access`, `iat`, `nbf`, `exp`
  (at most one hour after `iat`), `jti` (unique per token), and optionally `dev` (device) and
  `sid` (session).

Aureon never accepts a token it issued for another audience, and never issues one with a scope
it does not define. Verification checks the signature, the algorithm, issuer, audience, expiry,
the required claims, the scope names, and revocation (by `jti` and by subject cutoff). A store
failure during the revocation check fails closed.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from app.orchestrator.revocation import MAX_TOKEN_LIFETIME_SECONDS, RevocationStore
from app.orchestrator.scopes import AUDIENCES, SCOPES

ALG = "EdDSA"
TOKEN_TYPE = "access"  # noqa: S105 - the `typ` claim value, not a credential
SUBJECT_MAX_LEN = 128
DEVICE_MAX_LEN = 64


class TokenError(Exception):
    """A token or token request was refused. `code` is a stable machine-readable reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _public_raw(pub: Ed25519PublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_id(pub: Ed25519PublicKey) -> str:
    return hashlib.sha256(_public_raw(pub)).hexdigest()[:24]


@dataclass(frozen=True, slots=True)
class SigningKey:
    kid: str
    private: Ed25519PrivateKey

    @property
    def public(self) -> Ed25519PublicKey:
        return self.private.public_key()

    def jwk(self) -> dict[str, str]:
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "kid": self.kid,
            "use": "sig",
            "alg": ALG,
            "x": _b64url(_public_raw(self.public)),
        }


def load_signing_key(pem: str) -> SigningKey:
    """Parse an unencrypted PKCS#8 Ed25519 private key. Anything else is refused."""
    key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("the orchestrator signing key must be an Ed25519 private key")
    return SigningKey(kid=key_id(key.public_key()), private=key)


def generate_signing_key_pem() -> str:
    """A fresh key in PEM, for local development and tests. Never commit one."""
    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


def keys_from_jwks(doc: Mapping[str, Any]) -> dict[str, Ed25519PublicKey]:
    """Verification keys from a JWKS document (Ed25519 OKP keys only; anything else is skipped).

    This is how a verifier in another process (the Freefall mock, or Freefall itself) pins
    Aureon's keys: fetch `{issuer}/jwks`, then call this."""
    out: dict[str, Ed25519PublicKey] = {}
    for jwk in doc.get("keys", []):
        if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519" or jwk.get("alg") != ALG:
            continue
        kid = str(jwk.get("kid", ""))
        x = str(jwk.get("x", ""))
        try:
            raw = base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
            out[kid] = Ed25519PublicKey.from_public_bytes(raw)
        except (ValueError, TypeError):
            continue
    return out


def jwks(keys: Iterable[SigningKey]) -> dict[str, list[dict[str, str]]]:
    """The public JWKS document. Contains no private material."""
    return {"keys": [k.jwk() for k in keys]}


@dataclass(frozen=True, slots=True)
class Principal:
    """A verified token: who it speaks for, for which audience, with which scopes."""

    subject: str
    audience: str
    scopes: frozenset[str]
    jti: str
    issued_at: int
    expires_at: int
    device_id: str | None = None
    session_id: str | None = None
    actor: str | None = None

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def _check_request(
    subject: str, audience: str, scopes: Iterable[str], ttl_seconds: int, device_id: str | None
) -> frozenset[str]:
    if not subject or len(subject) > SUBJECT_MAX_LEN or any(c.isspace() for c in subject):
        raise TokenError("invalid_subject")
    if audience not in AUDIENCES:
        raise TokenError("invalid_audience")
    wanted = frozenset(scopes)
    if not wanted:
        raise TokenError("no_scopes")
    if not wanted <= SCOPES.keys():
        raise TokenError("unknown_scope")
    if not 0 < ttl_seconds <= MAX_TOKEN_LIFETIME_SECONDS:
        raise TokenError("invalid_ttl")
    if device_id is not None and (not device_id or len(device_id) > DEVICE_MAX_LEN):
        raise TokenError("invalid_device")
    return wanted


def issue(
    key: SigningKey,
    *,
    issuer: str,
    subject: str,
    audience: str,
    scopes: Iterable[str],
    ttl_seconds: int,
    now: datetime | None = None,
    device_id: str | None = None,
    session_id: str | None = None,
    actor: str | None = None,
) -> tuple[str, Principal]:
    """Mint one token. `now` is injectable so tests can mint already-expired tokens.

    `actor` records delegation (RFC 8693 `act`): `sub` is the person the action is for, `actor`
    is the service that performs it. Verifiers can then audit both."""
    wanted = _check_request(subject, audience, scopes, ttl_seconds, device_id)
    iat = int((now or datetime.now(UTC)).timestamp())
    exp = iat + ttl_seconds
    jti = secrets.token_urlsafe(16)
    claims: dict[str, Any] = {
        "iss": issuer,
        "sub": subject,
        "aud": audience,
        "scope": " ".join(sorted(wanted)),
        "typ": TOKEN_TYPE,
        "iat": iat,
        "nbf": iat,
        "exp": exp,
        "jti": jti,
    }
    if device_id is not None:
        claims["dev"] = device_id
    if session_id is not None:
        claims["sid"] = session_id
    if actor is not None:
        if not actor or len(actor) > SUBJECT_MAX_LEN or any(c.isspace() for c in actor):
            raise TokenError("invalid_subject")
        claims["act"] = {"sub": actor}
    token = jwt.encode(claims, key.private, algorithm=ALG, headers={"kid": key.kid, "typ": "JWT"})
    principal = Principal(
        subject=subject,
        audience=audience,
        scopes=wanted,
        jti=jti,
        issued_at=iat,
        expires_at=exp,
        device_id=device_id,
        session_id=session_id,
        actor=actor,
    )
    return token, principal


async def verify(
    token: str,
    *,
    keys: Mapping[str, Ed25519PublicKey],
    issuer: str,
    audience: str,
    revocations: RevocationStore,
    leeway_seconds: int = 30,
) -> Principal:
    """Verify a token for `audience`. Raises TokenError with a stable reason on any failure."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise TokenError("malformed") from exc
    if header.get("alg") != ALG:
        raise TokenError("bad_algorithm")
    public = keys.get(str(header.get("kid", "")))
    if public is None:
        raise TokenError("unknown_key")
    try:
        claims = jwt.decode(
            token,
            public,
            algorithms=[ALG],
            audience=audience,
            issuer=issuer,
            leeway=leeway_seconds,
            options={"require": ["exp", "iat", "nbf", "iss", "aud", "sub", "jti"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise TokenError("wrong_audience") from exc
    except jwt.InvalidIssuerError as exc:
        raise TokenError("wrong_issuer") from exc
    except jwt.MissingRequiredClaimError as exc:
        raise TokenError("malformed") from exc
    except jwt.PyJWTError as exc:
        raise TokenError("invalid_signature") from exc

    if claims.get("typ") != TOKEN_TYPE:
        raise TokenError("wrong_type")
    scope_claim = claims.get("scope")
    if not isinstance(scope_claim, str):
        raise TokenError("malformed")
    scopes = frozenset(scope_claim.split())
    if not scopes <= SCOPES.keys():
        raise TokenError("unknown_scope")
    jti = str(claims["jti"])
    subject = str(claims["sub"])
    iat = int(claims["iat"])
    try:
        if await revocations.is_token_revoked(jti):
            raise TokenError("revoked")
        cutoff = await revocations.subject_cutoff(subject)
    except TokenError:
        raise
    except Exception as exc:  # any store failure (RevocationError, a Redis error): fail closed
        raise TokenError("revocation_unavailable") from exc
    if cutoff is not None and iat <= cutoff:
        raise TokenError("revoked")

    device = claims.get("dev")
    session = claims.get("sid")
    act = claims.get("act")
    actor = act.get("sub") if isinstance(act, dict) else None
    return Principal(
        subject=subject,
        audience=str(claims["aud"]),
        scopes=scopes,
        jti=jti,
        issued_at=iat,
        expires_at=int(claims["exp"]),
        device_id=str(device) if device is not None else None,
        session_id=str(session) if session is not None else None,
        actor=str(actor) if actor is not None else None,
    )
