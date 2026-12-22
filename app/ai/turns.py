"""Running chat turns by `turn_id`, so the user can stop one (docs/48-ai-workspace-api.md).

The client sends its own `turn_id` (a UUID) with POST /api/ai/chat. The id is claimed once:
a repeat answers 409 `duplicate_turn` (Redis SET NX for a day, and in memory when Redis is
down). While the turn runs, POST /api/ai/chat/{turn_id}/cancel from the same user cancels the
task that streams the model's answer; the chat route then saves the partial answer with
status `cancelled` and sends a `cancelled` event. Closing the SSE connection alone never
cancels anything.

The registry lives in the API process (the API runs one uvicorn process; see the Dockerfile).
Another user's turn id is treated as unknown.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import get_logger

log = get_logger("ai.turns")

CLAIM_TTL_SECONDS = 24 * 3600
MAX_SEEN = 10_000


@dataclass(slots=True)
class RunningTurn:
    user_id: uuid.UUID
    task: asyncio.Task[Any] | None = None
    cancelled: bool = False
    started: float = field(default_factory=time.monotonic)


class TurnRegistry:
    def __init__(self) -> None:
        self._running: dict[uuid.UUID, RunningTurn] = {}
        self._seen: dict[uuid.UUID, tuple[uuid.UUID, float]] = {}

    def _remember(self, turn_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        now = time.monotonic()
        if len(self._seen) > MAX_SEEN:
            cutoff = now - CLAIM_TTL_SECONDS
            self._seen = {k: v for k, v in self._seen.items() if v[1] > cutoff}
            while len(self._seen) > MAX_SEEN:  # still full: drop the oldest
                self._seen.pop(next(iter(self._seen)))
        if turn_id in self._seen:
            return False
        self._seen[turn_id] = (user_id, now)
        return True

    async def claim(self, redis: Any, turn_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """True the first time a turn id is used; False for a repeat (any user)."""
        if not self._remember(turn_id, user_id):
            return False
        if redis is not None:
            try:
                fresh = await redis.set(
                    f"ai:turn:{turn_id}", str(user_id), nx=True, ex=CLAIM_TTL_SECONDS
                )
            except Exception as exc:  # pragma: no cover - fail open on a Redis outage
                log.warning("ai_turn_claim_unavailable", error=type(exc).__name__)
                return True
            if not fresh:
                return False
        return True

    def start(self, turn_id: uuid.UUID, user_id: uuid.UUID) -> RunningTurn:
        turn = RunningTurn(user_id)
        self._running[turn_id] = turn
        return turn

    def finish(self, turn_id: uuid.UUID) -> None:
        self._running.pop(turn_id, None)

    def known(self, turn_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        seen = self._seen.get(turn_id)
        return seen is not None and seen[0] == user_id

    def cancel(self, turn_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """Stop the user's running turn. False when it is not running (or not theirs)."""
        turn = self._running.get(turn_id)
        if turn is None or turn.user_id != user_id or turn.cancelled:
            return False
        turn.cancelled = True
        if turn.task is not None and not turn.task.done():
            turn.task.cancel()
        return True


TURNS = TurnRegistry()

__all__ = ["TURNS", "RunningTurn", "TurnRegistry"]
