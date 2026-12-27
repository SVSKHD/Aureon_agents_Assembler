"""Owner-only status of the staged Studio backend."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.api.ui import ui_module
from app.auth.deps import AdminRequired, SettingsDep
from app.studio.settings import StudioSettingsDep

UI_MODULE = ui_module("studio", label="Spasta Studio", group="dev", icon="film", order=57)
router = APIRouter(prefix="/v1/studio", tags=["studio"])


@router.get("/integration-status")
async def integration_status(
    _: AdminRequired, settings: SettingsDep, studio: StudioSettingsDep
) -> dict[str, Any]:
    """Read-only capability status; never initialize B8, log credentials, or start jobs."""
    preview = studio.STUDIO_DEV_PREVIEW_ENABLED and settings.ENV.value in ("dev", "test")
    return {
        "referenceVersion": "B8",
        "previewConfigured": preview,
        "productionReady": False,
        "storage": "isolated-development-only",
        "externalExecution": False,
        "next": ["postgres-port", "session-bound-oauth", "scheduler-provider-adapters"],
    }
