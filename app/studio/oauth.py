"""Connecting a publishing account: one-time login state bound to person, session and brand.

The platform's redirect is a cross-site navigation, so the Spasta session cookies
(SameSite=Strict) do not come with it. As for the Dhan login (app/services/dhan_login_handoff.py):

    POST .../connect           connect permission + CSRF. A random state goes into the platform's
                               URL and into an HttpOnly, SameSite=Lax cookie of this browser;
                               Redis keeps its hash with the user, session, brand and platform.
    GET  .../oauth/../callback public. The state in the URL must equal the cookie's and be live;
                               the code is stored once, encrypted. The browser learns "ready".
    POST .../connect/complete  connect permission + CSRF. Claims the code atomically, once, and
                               only for the same user, session, brand and platform.

Neither the state, the code nor a token is ever logged or returned.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from typing import Any, Literal

from redis.asyncio import Redis

from app.core.config import Settings
from app.services.app_settings import Cipher
from app.studio.errors import StudioError

PREFIX = "studio:oauth:"
COOKIE_PATH = "/api/v1/studio"
TTL_S = 600

_RETURN = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 'missing' end
local rec = cjson.decode(raw)
if rec['platform'] ~= ARGV[1] then return 'missing' end
if rec['code'] then return 'duplicate' end
rec['code'] = ARGV[2]
redis.call('SET', KEYS[1], cjson.encode(rec), 'KEEPTTL')
return 'ok'
"""
# A wrong person, session or brand is refused and the record stays for its owner.
_CLAIM = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 'missing' end
local rec = cjson.decode(raw)
if rec['user'] ~= ARGV[1] or rec['session'] ~= ARGV[2] or rec['brand'] ~= ARGV[3] then
  return 'other'
end
if not rec['code'] then return 'waiting' end
redis.call('DEL', KEYS[1])
return raw
"""


@dataclass(frozen=True, slots=True)
class Owner:
    user_id: str
    session_id: str
    brand: str


def cookie_name(settings: Settings) -> str:
    return "__Secure-aureon_studio_oauth" if settings.COOKIE_SECURE else "aureon_studio_oauth"


def _key(state: str) -> str:
    return PREFIX + hashlib.sha256(state.encode()).hexdigest()


def valid_state(state: str | None) -> bool:
    return state is not None and len(state) == 43 and all(c.isalnum() or c in "-_" for c in state)


def same_state(cookie: str | None, returned: str | None) -> bool:
    return (
        valid_state(cookie)
        and valid_state(returned)
        and hmac.compare_digest(str(cookie).encode(), str(returned).encode())
    )


async def begin(redis: Redis, owner: Owner, platform: str) -> str:
    state = secrets.token_urlsafe(32)
    rec = {
        "user": owner.user_id,
        "session": owner.session_id,
        "brand": owner.brand,
        "platform": platform,
    }
    await redis.set(_key(state), json.dumps(rec), ex=TTL_S)
    return state


def _text(out: Any) -> str:
    return out.decode() if isinstance(out, bytes) else str(out)


async def record_return(
    redis: Redis, cipher: Cipher, state: str, platform: str, code: str
) -> Literal["ok", "missing", "duplicate"]:
    out = await redis.eval(_RETURN, 1, _key(state), platform, cipher.encrypt(code))
    return _text(out)  # type: ignore[return-value]


async def claim(redis: Redis, cipher: Cipher, state: str, owner: Owner) -> tuple[str, str]:
    """(platform, code), once."""
    out = _text(
        await redis.eval(_CLAIM, 1, _key(state), owner.user_id, owner.session_id, owner.brand)
    )
    if out == "missing":
        raise StudioError(409, "login_expired", "This login expired or was already used.")
    if out == "other":
        raise StudioError(
            403, "login_other_owner", "This login was started by another person, session or brand."
        )
    if out == "waiting":
        raise StudioError(409, "login_not_returned", "Finish the login on the platform's page.")
    rec = json.loads(out)
    return rec["platform"], cipher.decrypt(rec["code"])
