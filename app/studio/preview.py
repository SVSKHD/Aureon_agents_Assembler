"""Development-only, same-origin bridge to the imported Studio reference.

No production DB, tokens, background service, external provider or public callback here.
The host supplies its existing admin + CSRF dependency.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.routing import APIRoute

PREFIX = "/api/v1/studio"

# Fail closed: new B8 routes do NOT automatically appear in the native API.
# The bridge deliberately cannot schedule/publish posts, request AI, render jobs,
# modify connection credentials, acknowledge calendar events or clean media.
PREVIEW_ROUTES = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/brands"),
        ("GET", "/brands/{brand}/projects"),
        ("POST", "/brands/{brand}/imports"),
        ("GET", "/brands/{brand}/projects/{pid}"),
        ("PATCH", "/brands/{brand}/projects/{pid}"),
        ("GET", "/brands/{brand}/projects/{pid}/assets/{aid}"),
        ("GET", "/brands/{brand}/projects/{pid}/revisions"),
        ("GET", "/brands/{brand}/projects/{pid}/render-plan"),
        ("POST", "/brands/{brand}/projects/{pid}/frame-edits"),
        ("POST", "/brands/{brand}/projects/{pid}/approve"),
        ("GET", "/brands/{brand}/render-jobs/{jid}"),
        ("GET", "/brands/{brand}/render-artifacts/{aid}"),
        ("GET", "/brands/{brand}/accounts"),
        ("GET", "/brands/{brand}/publications"),
        ("GET", "/brands/{brand}/calendar"),
        ("GET", "/brands/{brand}/projects/{pid}/retention"),
        ("GET", "/storage"),
    }
)


def _private_dir(path: Path) -> None:
    # The operator creates the directory first. Never follow a symlink or create a
    # new data mount on SSD when the requested mount is absent.
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("Studio preview requires a dedicated absolute non-symlink directory")
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Studio preview directories must be owned by the API user and private")


def build_preview_router(
    *,
    enabled: bool,
    environment: str,
    root: Path | None,
    authorize: Callable[..., Any],
    production_marker: str = ".spasta-data-mounted",
) -> APIRouter | None:
    """Mount a narrow reference surface only in an explicitly enabled dev/test app."""
    if not enabled or environment not in {"dev", "test"}:
        return None

    if root is None:
        raise ValueError("Set STUDIO_PREVIEW_ROOT to a dedicated private directory")
    _private_dir(root)
    # The production HDD carries this marker; the reference never runs on that disk.
    if any((d / production_marker).exists() for d in (root, *root.parents)):
        raise ValueError("Studio preview refuses a disk that carries the production marker")
    media = root / "media"
    db_dir = root / "db"
    _private_dir(media)
    _private_dir(db_dir)
    db_path = db_dir / "studio.sqlite3"
    if db_path.exists() or db_path.is_symlink():
        info = db_path.lstat()
        if (
            db_path.is_symlink()
            or not db_path.is_file()
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError("Studio preview database must be a private regular file")

    # Optional dependencies are only needed when this preview is enabled.
    from app.studio.b8.studio_backend.analytics import AnalyticsConfig
    from app.studio.b8.studio_backend.app import create_app
    from app.studio.b8.studio_backend.core import Settings
    from app.studio.b8.studio_backend.gateway import RunnerConfig
    from app.studio.b8.studio_backend.instagram import InstagramConfig
    from app.studio.b8.studio_backend.providers import ProviderConfig
    from app.studio.b8.studio_backend.publishing import PublishConfig
    from app.studio.b8.studio_backend.rendering import RenderConfig
    from app.studio.b8.studio_backend.retention import CleanupConfig

    # Pass all configurations explicitly, so a stray STUDIO_* environment variable
    # cannot switch on any side effect. No development bearer is accepted at the host.
    reference = create_app(
        Settings(media, db_path, secrets.token_urlsafe(32)),
        runner=RunnerConfig(),
        provider_config=ProviderConfig(),
        render_config=RenderConfig(),
        publish_config=PublishConfig(),
        analytics_config=AnalyticsConfig(),
        cleanup_config=CleanupConfig(),
        instagram_config=InstagramConfig(),
        authorization_dependency=authorize,
    )
    selected = APIRouter()
    found: set[tuple[str, str]] = set()
    for route in reference.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith(PREFIX + "/"):
            continue
        keys = {(method, route.path[len(PREFIX) :]) for method in route.methods or ()}
        if keys and keys <= PREVIEW_ROUTES:
            found.update(keys)
            # The generic UI must never generate controls for the imported reference.
            route.openapi_extra = {
                "x-ui": {"module": "studio", "roles": ["admin"], "danger": "hidden"}
            }
            selected.routes.append(route)
    if found != PREVIEW_ROUTES:
        raise RuntimeError("Studio preview contract changed; update the explicit route allowlist")

    router = APIRouter()
    # Defense in depth: even if a reference handler loses its auth dependency, the
    # native outer router still enforces the supplied host admin/CSRF dependency.
    router.include_router(selected, dependencies=[Depends(authorize)])
    return router
