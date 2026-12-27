"""Studio adapter boundary tests (no DB service or network needed)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Annotated
from unittest.mock import patch

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.testclient import TestClient

from app.studio.preview import PREFIX, PREVIEW_ROUTES, build_preview_router


def host_admin(
    request: Request,
    role: Annotated[str | None, Header()] = None,
    csrf: Annotated[str | None, Header()] = None,
) -> None:
    """A test double for the Aureon dependency, not an alternate production login."""
    if role is None:
        raise HTTPException(401)
    if role != "admin" or (request.method not in {"GET", "HEAD"} and csrf != "fixture"):
        raise HTTPException(403)


class StudioPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel in ("studio-preview", "studio-preview/media", "studio-preview/db"):
            (self.root / rel).mkdir(mode=0o700)

    def test_disabled_and_production_never_touch_disk(self) -> None:
        nonexistent = self.root / "not-mounted"
        for enabled, env in ((False, "dev"), (True, "prod"), (True, "unknown")):
            assert (
                build_preview_router(
                    enabled=enabled, environment=env, root=nonexistent, authorize=host_admin
                )
                is None
            )
        assert not nonexistent.exists()

    def test_missing_and_symlink_root_are_rejected(self) -> None:
        with self.assertRaises((ValueError, FileNotFoundError)):
            build_preview_router(
                enabled=True,
                environment="dev",
                root=self.root / "missing",
                authorize=host_admin,
            )
        link = self.root / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            build_preview_router(enabled=True, environment="test", root=link, authorize=host_admin)

    def test_allowlist_admin_guard_and_import(self) -> None:
        # Even caller-controlled environment toggles cannot enable reference workers.
        flags = {
            "STUDIO_LOCAL_RENDER_ENABLED": "1",
            "STUDIO_LOCAL_CLEANUP_ENABLED": "1",
            "STUDIO_PUBLISH_ENABLED": "1",
            "STUDIO_PROVIDER_ENABLED": "1",
            "STUDIO_IG_OAUTH_ENABLED": "1",
            "STUDIO_IG_PUBLISH_ENABLED": "1",
        }
        with patch.dict("os.environ", flags):
            router = build_preview_router(
                enabled=True,
                environment="test",
                root=self.root / "studio-preview",
                authorize=host_admin,
            )
        assert router is not None
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            assert len(app.openapi()["paths"]) <= len(PREVIEW_ROUTES)
            assert client.get(PREFIX + "/health").status_code == 401
            assert client.get(PREFIX + "/health", headers={"role": "user"}).status_code == 403
            assert (
                client.get(PREFIX + "/health", headers={"Authorization": "Bearer dev"}).status_code
                == 401
            )
            admin = {"role": "admin"}
            health = client.get(PREFIX + "/health", headers=admin).json()["capabilities"]
            for key in (
                "cliExecution",
                "voiceProvider",
                "imageProvider",
                "localFrameRendering",
                "publishing",
                "instagramOAuth",
                "instagramDirectPublishing",
                "analytics",
                "cleanupExecution",
                "productionAuth",
            ):
                assert health[key] is False, key
            assert {
                x["id"] for x in client.get(PREFIX + "/brands", headers=admin).json()["brands"]
            } == {"motiondozze", "svskhd", "sevenhills"}
            assert (
                client.get(PREFIX + "/brands/aquakart/projects", headers=admin).status_code == 404
            )
            assert client.get(PREFIX + "/oauth/instagram/callback").status_code == 404
            assert client.get(PREFIX + "/oauth/instagram/media/fixture").status_code == 404
            for suffix in (
                "/brands/motiondozze/publications",
                "/brands/motiondozze/oauth/instagram/start",
                "/brands/motiondozze/creative/jobs",
                "/brands/motiondozze/providers/voice/requests",
            ):
                assert client.post(PREFIX + suffix, headers=admin, json={}).status_code in {
                    404,
                    405,
                }

            base = PREFIX + "/brands/motiondozze"
            folder = self.root / "studio-preview/media/motiondozze/video"
            folder.mkdir(parents=True)
            (folder / "clip.mp4").write_bytes(b"test fixture only")
            (folder / "manifest.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "brand_id": "motiondozze",
                        "project_id": "video",
                        "title": "Test clip",
                        "assets": [{"id": "clip", "path": "clip.mp4", "role": "original_video"}],
                    }
                )
            )
            assert (
                client.post(base + "/imports", headers=admin, json={"folder": "video"}).status_code
                == 403
            )
            allowed = client.post(
                base + "/imports", headers={**admin, "csrf": "fixture"}, json={"folder": "video"}
            )
            assert allowed.status_code == 200, allowed.text
            assert (
                client.get(PREFIX + "/brands/svskhd/projects/video", headers=admin).status_code
                == 404
            )
