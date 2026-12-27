"""Real Aureon router/session wiring checks; no lifespan/production services."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth.deps import get_current, require_admin
from app.auth.security import csrf_token_for
from app.core.config import Environment, Settings
from app.main import create_app
from app.studio.preview import PREFIX, build_preview_router


def test_main_default_and_prod_never_mount_reference(settings: Settings) -> None:
    # No lifespan starts here. The actual app factory still runs UI/OpenAPI checks.
    for cfg in (
        settings.model_copy(update={"STUDIO_DEV_PREVIEW_ENABLED": False}),
        settings.model_copy(update={"ENV": Environment.PROD, "STUDIO_DEV_PREVIEW_ENABLED": True}),
    ):
        app = create_app(cfg)
        paths = app.openapi()["paths"]
        assert PREFIX + "/integration-status" in paths
        assert PREFIX + "/brands" not in paths
        assert not (cfg.DATA_ROOT / "studio-preview").exists()


def test_real_admin_and_csrf_dependency(settings: Settings) -> None:
    root = settings.DATA_ROOT / "studio-preview"
    root.mkdir(mode=0o700)
    (root / "media").mkdir(mode=0o700)
    (root / "db").mkdir(mode=0o700)
    router = build_preview_router(
        enabled=True, environment="test", data_root=settings.DATA_ROOT, authorize=require_admin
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
