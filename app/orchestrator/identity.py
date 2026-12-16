"""Wiring for Aureon's token issuer: settings -> signing key, issuer, revocation store.

`build_identity` returns None when ORCH_SIGNING_KEY is unset, so the orchestrator endpoints
answer 503 and the JWKS is empty. A bad key fails at startup (see `app/main.py`), never later.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.core.config import Settings
from app.orchestrator import tokens
from app.orchestrator.revocation import RevocationStore, build_store


@dataclass(frozen=True, slots=True)
class Identity:
    issuer: str
    signing: tokens.SigningKey
    ttl_seconds: int
    leeway_seconds: int
    revocations: RevocationStore

    @property
    def verification_keys(self) -> dict[str, Ed25519PublicKey]:
        # One key today. Rotation adds the new key here before it starts signing, and removes
        # the old one only after its last token has expired.
        return {self.signing.kid: self.signing.public}

    @property
    def jwks(self) -> dict[str, list[dict[str, str]]]:
        return tokens.jwks([self.signing])


def build_identity(settings: Settings, redis: Any | None) -> Identity | None:
    if not settings.orch_identity_enabled:
        return None
    assert settings.ORCH_SIGNING_KEY is not None  # orch_identity_enabled guarantees it
    signing = tokens.load_signing_key(settings.ORCH_SIGNING_KEY.get_secret_value())
    return Identity(
        issuer=settings.ORCH_TOKEN_ISSUER.rstrip("/"),
        signing=signing,
        ttl_seconds=settings.ORCH_ACCESS_TOKEN_TTL_SECONDS,
        leeway_seconds=settings.ORCH_CLOCK_LEEWAY_SECONDS,
        revocations=build_store(redis),
    )


async def verify_bearer(identity: Identity, token: str, audience: str) -> tokens.Principal:
    """Verify a token for `audience` against this issuer. TokenError on any failure."""
    return await tokens.verify(
        token,
        keys=identity.verification_keys,
        issuer=identity.issuer,
        audience=audience,
        revocations=identity.revocations,
        leeway_seconds=identity.leeway_seconds,
    )
