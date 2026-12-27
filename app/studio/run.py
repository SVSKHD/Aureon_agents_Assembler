"""What a Studio job handler gets and gives back (the worker is app/workers/studio.py)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.studio import StudioJob
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettings

if TYPE_CHECKING:
    from app.studio.media import MediaTools

Apply = Callable[[AsyncSession], Awaitable[dict[str, Any] | None]]


class RetryLater(Exception):
    """Queue the job again: a temporary problem (with backoff), or a poll (`delay_s`)."""

    def __init__(self, code: str, message: str, delay_s: int | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.delay_s = code, message, delay_s


class NeedsReview(Exception):
    """The outcome of paid or external work is unknown: never repeat it automatically."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class Cancelled(Exception):
    """The job was cancelled or its lease was lost, and the handler stopped."""


@dataclass(slots=True)
class Outcome:
    result: dict[str, Any]
    # Database changes, committed together with the job's end. May return the final result.
    apply: Apply | None = None
    # How the job ends. A refused post is a failed job whose own record says why.
    status: str = "succeeded"
    code: str | None = None
    message: str | None = None


@dataclass
class JobRun:
    job: StudioJob
    settings: Settings
    studio: StudioSettings
    files: StudioFiles
    maker: async_sessionmaker[AsyncSession]
    tools: MediaTools
    # Tests replace the network here.
    transport: httpx.AsyncBaseTransport | None = None
    progress: int = 0
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    # Set with either of them: a running tool is killed at once.
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    def check(self) -> None:
        if self.stop.is_set():
            raise Cancelled


Handler = Callable[[JobRun], Awaitable[Outcome]]
