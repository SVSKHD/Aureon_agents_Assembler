"""What a Studio job handler gets and gives back (the worker is app/workers/studio.py)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.studio import StudioAsset, StudioJob
from app.studio.errors import StudioError
from app.studio.files import Identity, StudioFiles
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
    # Files whose content this job has read and compared.
    checked: dict[str, Identity] = field(default_factory=dict)

    async def verify(self, asset: StudioAsset) -> None:
        """Is this the registered file? Its content is read once per job; after that a look at
        the file's size, time and number shows whether it is still the same one."""
        known = self.checked.get(asset.path)
        if known is not None:
            if await asyncio.to_thread(self.files.identity, asset.path) != known:
                raise StudioError(409, "asset_changed", f"Asset {asset.id} changed meanwhile.")
            return
        self.checked[asset.path] = await asyncio.to_thread(self.files.verify, asset)

    async def unchanged(self) -> None:
        """Before a result is kept: every file it was made of is still the one that was read."""
        for path, known in self.checked.items():
            if await asyncio.to_thread(self.files.identity, path) != known:
                raise StudioError(409, "asset_changed", "A file changed while it was being used.")

    def check(self) -> None:
        if self.stop.is_set():
            raise Cancelled


Handler = Callable[[JobRun], Awaitable[Outcome]]
