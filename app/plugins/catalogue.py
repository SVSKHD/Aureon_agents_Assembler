"""The in-process plugin catalogue: the PluginSpecs this process can execute
(docs/platform/PLUGIN_REGISTRY.md).

Two halves, never confused:

* the *catalogue* (this module) is code: `PluginSpec`s with handlers, imported only from this
  repository (`app.plugins.library.builtin_plugins()`); nothing here imports a module named by a
  user or a database row;
* the *registry* (app/plugins/registry.py) is data: `plugins.plugin_versions` rows, immutable,
  with lifecycle. Execution needs both, and the executor refuses when the in-process spec's
  checksum differs from the registered row (code changed without a version bump).

`sync_at_startup()` registers the built-in catalogue idempotently in the API lifespan and in the
orchestrator worker before its first pass.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.plugins.contract import PluginSpec

log = get_logger("plugins.catalogue")

STARTUP_ACTOR = "system:catalogue-sync"
STARTUP_SYNC_TIMEOUT_SECONDS = 15.0


class DuplicatePluginVersion(ValueError):
    """The same (plugin_id, version) appears twice in one catalogue."""


def load_builtin_catalogue() -> list[PluginSpec]:
    """The built-in capability library plus the Phase 3 future contracts (describe-only,
    registered as drafts), or [] while the library is not installed in this tree.

    Fixed in-repo module names only (never user or DB supplied)."""
    specs: list[PluginSpec] = []
    for module_name, attr in (
        ("app.plugins.library", "builtin_plugins"),
        ("app.plugins.adapters.future", "future_contracts"),
    ):
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise
            continue
        factory = getattr(module, attr, None)
        if factory is not None:
            specs.extend(factory())
    return specs


class Catalogue:
    """An immutable index of specs by exact (plugin_id, version)."""

    def __init__(self, specs: Iterable[PluginSpec]) -> None:
        index: dict[tuple[str, str], PluginSpec] = {}
        for spec in specs:
            key = (spec.plugin_id, spec.version)
            if key in index:
                raise DuplicatePluginVersion(f"{spec.ref} appears twice in the catalogue")
            index[key] = spec
        self._index = index

    def get(self, plugin_id: str, version: str) -> PluginSpec | None:
        return self._index.get((plugin_id, version))

    def specs(self) -> list[PluginSpec]:
        return [self._index[k] for k in sorted(self._index)]

    def __len__(self) -> int:
        return len(self._index)


_current: Catalogue | None = None


def current() -> Catalogue:
    """The catalogue of this process (built-ins, loaded once)."""
    global _current
    if _current is None:
        _current = Catalogue(load_builtin_catalogue())
    return _current


def install(catalogue: Catalogue | None) -> None:
    """Replace the process catalogue (tests; None reloads the built-ins on next use)."""
    global _current
    _current = catalogue


async def sync_at_startup(
    sm: async_sessionmaker[AsyncSession], settings: Settings, *, where: str
) -> None:
    """Register the built-in catalogue. Never raises: a database outage or a version conflict
    is logged, and the affected plugins stay unexecutable (the executor checks checksums)."""
    if not settings.PLUGINS_SYNC_ON_STARTUP:
        return
    from app.plugins import registry  # local: registry imports models and services

    async def _run() -> None:
        cat = current()
        async with sm() as db:
            try:
                report = await registry.sync_catalogue(db, cat.specs(), actor=STARTUP_ACTOR)
            except registry.VersionConflict as exc:
                report = exc.report
                log.error("plugin_version_conflict", where=where, refs=exc.refs)
            await db.commit()
        log.info(
            "plugin_catalogue_synced",
            where=where,
            inserted=len(report.inserted),
            unchanged=len(report.unchanged),
            conflicts=len(report.conflicts),
        )

    try:
        await asyncio.wait_for(_run(), STARTUP_SYNC_TIMEOUT_SECONDS)
    except Exception as exc:  # the class only: messages can carry connection details
        log.warning("plugin_catalogue_sync_failed", where=where, error=type(exc).__name__)
