"""Audiences and permission scopes for Aureon-issued tokens (docs/41-identity-contract.md).

A token names ONE audience (the service that must accept it) and carries only the scopes that
audience needs. Adding a scope is a reviewed change here: a token can never carry a scope this
module does not define, and verification refuses any token that does.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from app.music.scopes import SCOPES as MUSIC_SCOPES

# The audiences Aureon mints tokens for. `aureon` is this API; `freefall` is the Freefall agent.
# Future external agents get their own audience when they are registered.
AUDIENCES: frozenset[str] = frozenset({"aureon", "freefall"})

SCOPES: Mapping[str, str] = MappingProxyType(
    {
        "agents:read": "List agents and read their health and manifests.",
        "freefall:read": "Read Freefall health, capabilities, devices, sessions, tasks and events.",
        "freefall:devices:manage": "Approve device pairing and revoke devices.",
        "freefall:sessions:manage": "Create, authorize and stop device sessions.",
        "freefall:tasks:manage": "Submit and cancel background tasks.",
        "freefall:emergency_stop": "Stop every listed Freefall session at once.",
        # Aureon Music (docs/46): an `aureon` token with these acts on /api/v1/music.
        **MUSIC_SCOPES,
    }
)

# Scopes that a signed-in user with the admin role may request. Every other user gets
# `agents:read` only. Service identities mint their own scopes (see the Freefall adapter).
ADMIN_SCOPES: frozenset[str] = frozenset(SCOPES)
USER_SCOPES: frozenset[str] = frozenset({"agents:read"})


def scopes_for_role(role: str) -> frozenset[str]:
    """What a signed-in user of this role may ask a token for."""
    return ADMIN_SCOPES if role == "admin" else USER_SCOPES
