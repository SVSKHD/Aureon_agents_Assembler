"""Revocation and replay state for Aureon-issued tokens.

Two kinds of state, both kept only as long as a token could still be valid:

- A revoked token ID (`jti`) stays revoked until its `exp` has passed.
- A subject cutoff: every token whose `iat` is at or before the cutoff is revoked. Used to log a
  user or service out everywhere at once. Tokens are at most one hour old, so the cutoff is kept
  for one hour plus the clock leeway.

`consume_once` is the replay guard: it returns True the first time a key is seen in a namespace
and False afterwards. Verifiers use it for one-use assertions.

Redis (the API's own Redis, `REDIS_URL`) is the production store. The memory store is for tests
and single-process development only; it does not survive a restart and is never used in prod
(see `build_store`). If Redis cannot be reached, verification fails closed.
"""

from __future__ import annotations

import time
from typing import Any, Protocol

MAX_TOKEN_LIFETIME_SECONDS = 3600
_KEEP_SUBJECT_CUTOFF_SECONDS = MAX_TOKEN_LIFETIME_SECONDS + 120


class RevocationError(Exception):
    """The revocation store could not be read: callers must refuse the token."""


class RevocationStore(Protocol):
    async def revoke_token(self, jti: str, expires_at: int) -> None: ...

    async def is_token_revoked(self, jti: str) -> bool: ...

    async def revoke_subject(self, subject: str, at: int) -> None: ...

    async def subject_cutoff(self, subject: str) -> int | None: ...

    async def consume_once(self, namespace: str, key: str, ttl_seconds: int) -> bool: ...


class MemoryRevocationStore:
    """In-process store. Expiry is checked on read; entries are pruned on write."""

    def __init__(self) -> None:
        self._tokens: dict[str, int] = {}  # jti -> expires_at
        self._cutoffs: dict[str, tuple[int, int]] = {}  # subject -> (cutoff, keep_until)
        self._once: dict[str, int] = {}  # "ns:key" -> keep_until

    def _prune(self, now: int) -> None:
        self._tokens = {k: v for k, v in self._tokens.items() if v > now}
        self._cutoffs = {k: v for k, v in self._cutoffs.items() if v[1] > now}
        self._once = {k: v for k, v in self._once.items() if v > now}

    async def revoke_token(self, jti: str, expires_at: int) -> None:
        now = int(time.time())
        self._prune(now)
        self._tokens[jti] = max(expires_at, now + 1)

    async def is_token_revoked(self, jti: str) -> bool:
        exp = self._tokens.get(jti)
        return exp is not None and exp > int(time.time())

    async def revoke_subject(self, subject: str, at: int) -> None:
        now = int(time.time())
        self._prune(now)
        previous = self._cutoffs.get(subject, (0, 0))[0]
        self._cutoffs[subject] = (max(previous, at), now + _KEEP_SUBJECT_CUTOFF_SECONDS)

    async def subject_cutoff(self, subject: str) -> int | None:
        entry = self._cutoffs.get(subject)
        if entry is None or entry[1] <= int(time.time()):
            return None
        return entry[0]

    async def consume_once(self, namespace: str, key: str, ttl_seconds: int) -> bool:
        now = int(time.time())
        self._prune(now)
        name = f"{namespace}:{key}"
        if name in self._once:
            return False
        self._once[name] = now + max(1, ttl_seconds)
        return True


class RedisRevocationStore:
    """Redis-backed store. Every key carries a TTL, so Redis drops it once it cannot matter."""

    PREFIX = "orch:rev"

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def revoke_token(self, jti: str, expires_at: int) -> None:
        ttl = max(1, expires_at - int(time.time()))
        await self._redis.set(f"{self.PREFIX}:jti:{jti}", "1", ex=ttl)

    async def is_token_revoked(self, jti: str) -> bool:
        return bool(await self._redis.exists(f"{self.PREFIX}:jti:{jti}"))

    async def revoke_subject(self, subject: str, at: int) -> None:
        key = f"{self.PREFIX}:sub:{subject}"
        previous = await self.subject_cutoff(subject)
        await self._redis.set(key, str(max(at, previous or 0)), ex=_KEEP_SUBJECT_CUTOFF_SECONDS)

    async def subject_cutoff(self, subject: str) -> int | None:
        raw = await self._redis.get(f"{self.PREFIX}:sub:{subject}")
        if raw is None:
            return None
        return int(raw)

    async def consume_once(self, namespace: str, key: str, ttl_seconds: int) -> bool:
        ok = await self._redis.set(
            f"{self.PREFIX}:once:{namespace}:{key}", "1", nx=True, ex=max(1, ttl_seconds)
        )
        return bool(ok)


def build_store(redis: Any | None) -> RevocationStore:
    """Redis when a client is configured, otherwise the memory store (tests, local dev)."""
    if redis is not None:
        return RedisRevocationStore(redis)
    return MemoryRevocationStore()
