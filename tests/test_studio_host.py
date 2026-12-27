"""Real Aureon router/session wiring checks; no lifespan/production services."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth.deps import get_current, require_admin
from app.auth.security import csrf_token_for
from app.core.config import Environment, Settings
from app.main import create_app
from app.studio.preview import PREFIX, build_preview_router
from app.studio.settings import StudioSettings, set_studio_settings


@pytest.fixture(autouse=True)
def _reset_studio_settings() -> Iterator[None]:
    yield
    set_studio_settings(None)


@pytest.fixture
def preview_root(tmp_path: Path) -> Path:
    root = tmp_path / "studio-preview"
    for d in (root, root / "media", root / "db"):
        d.mkdir(mode=0o700)
    return root


def test_main_default_and_prod_never_mount_reference(
    settings: Settings, preview_root: Path
) -> None:
    # No lifespan starts here. The actual app factory still runs UI/OpenAPI checks.
    on = StudioSettings(STUDIO_DEV_PREVIEW_ENABLED=True, STUDIO_PREVIEW_ROOT=preview_root)
    off = StudioSettings(STUDIO_DEV_PREVIEW_ENABLED=False, STUDIO_PREVIEW_ROOT=preview_root)
    for env, studio in ((settings.ENV, off), (Environment.PROD, on)):
        set_studio_settings(studio)
        app = create_app(settings.model_copy(update={"ENV": env}))
        paths = app.openapi()["paths"]
        assert PREFIX + "/integration-status" in paths
        assert PREFIX + "/brands" not in paths
        assert not list((preview_root / "db").iterdir())


def test_main_mounts_the_preview_only_with_a_dedicated_root(
    settings: Settings, preview_root: Path
) -> None:
    set_studio_settings(
        StudioSettings(STUDIO_DEV_PREVIEW_ENABLED=True, STUDIO_PREVIEW_ROOT=preview_root)
    )
    assert PREFIX + "/brands" in create_app(settings).openapi()["paths"]
    set_studio_settings(StudioSettings(STUDIO_DEV_PREVIEW_ENABLED=True, STUDIO_PREVIEW_ROOT=None))
    with pytest.raises(ValueError, match="STUDIO_PREVIEW_ROOT"):
        create_app(settings)


def test_preview_refuses_a_disk_with_the_production_marker(preview_root: Path) -> None:
    (preview_root.parent / ".spasta-data-mounted").touch()
    with pytest.raises(ValueError, match="production marker"):
        build_preview_router(
            enabled=True, environment="test", root=preview_root, authorize=require_admin
        )
    assert not list((preview_root / "db").iterdir())  # refused before SQLite was created


def test_real_admin_and_csrf_dependency(settings: Settings, preview_root: Path) -> None:
    router = build_preview_router(
        enabled=True, environment="test", root=preview_root, authorize=require_admin
    )
    assert router is not None
    app = FastAPI()
    app.state.settings = settings
    app.include_router(router)
    # Only session resolution is stubbed. Aureon's actual role and HMAC CSRF checks run.
    role: str | None = None
    token = "test-session-token"

    async def current() -> Any:
        if role is None:
            raise HTTPException(401)
        return SimpleNamespace(user=SimpleNamespace(role=SimpleNamespace(name=role)), token=token)

    app.dependency_overrides[get_current] = current
    path = PREFIX + "/brands/motiondozze/imports"
    with TestClient(app) as client:
        assert client.get(PREFIX + "/brands").status_code == 401
        role = "user"
        assert client.get(PREFIX + "/brands").status_code == 403
        role = "admin"
        assert client.get(PREFIX + "/brands").status_code == 200
        assert client.post(path, json={"folder": "not-present"}).status_code == 403
        csrf = csrf_token_for(token, settings.SECRET_KEY.get_secret_value())
        client.cookies.set(settings.csrf_cookie_name, csrf)
        # Auth passes, and the underlying B8 validates the folder (does not exist).
        assert (
            client.post(
                path, json={"folder": "not-present"}, headers={"x-csrf-token": csrf}
            ).status_code
            == 404
        )
