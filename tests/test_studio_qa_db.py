"""Studio checks through the API, the worker and an approval. FFmpeg is replaced by `FakeTools`."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings
from app.studio.settings import set_studio_settings
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    add_account,
    drain,
    facts_file,
    grant,
    import_project,
    make_folder,
    worker,
)
from tests.test_finance_db import EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
P = f"{API}/{BRAND}/projects/reel-1"
QUIET = {"picture.txt": "", "sound.txt": "lavfi.silence_start=0\nlavfi.r128.I=-70.000\n"}


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def test_a_failed_check_stops_the_approval_until_it_is_accepted(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        d = make_folder(settings)
        (d / "reel.mp4").write_bytes(facts_file(says=QUIET))
        cover = facts_file(kind="image", width=1080, height=1920, codec="mjpeg")
        (d / "cover.jpg").write_bytes(cover)
        await grant(env, "a")
        await grant(env, "b", caps=["view"])
        await import_project(env, settings)
        got = (await env.get("b", f"{P}/revisions/1/qa")).json()
        assert (got["status"], got["measured_at"], got["asset_id"]) == ("unknown", None, "video")
        assert "facts" in got["for_a_person"]
        body = {"asset_id": "video"}
        assert (await env.send("b", "POST", f"{P}/qa", json=body)).status_code == 403
        r = await env.send("a", "POST", f"{P}/qa", json={"asset_id": "cover"})
        assert r.json()["detail"]["code"] == "not_a_video"
        assert (await env.send("a", "POST", f"{P}/qa", json=body)).status_code == 202
        w = worker(settings, env.maker)
        await drain(w)
        got = (await env.get("b", f"{P}/revisions/1/qa")).json()
        checks = {c["id"]: c for c in got["checks"]}
        assert got["status"] == "fail" and checks["sound"]["at"] == [[0, 30]]

        account = await add_account(env)
        ask: dict[str, Any] = {
            "revision": 1, "destinations": [{"account_id": str(account), "post_type": "reel"}]
        }  # fmt: skip
        r = await env.send("a", "POST", f"{P}/approvals", json=ask)
        assert r.json()["detail"]["code"] == "checks_failed", r.text
        r = await env.send("a", "POST", f"{P}/approvals", json=ask | {"accept_failed_checks": True})
        assert r.status_code == 201, r.text
        assert await env.sql(
            "SELECT details->'despite_checks' FROM audit.audit_events "
            "WHERE event_type = 'studio.approved'"
        ) == [(["sound"],)]


async def test_every_export_is_checked_by_itself(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        d = make_folder(settings)
        says = {"picture.txt": "", "sound.txt": "lavfi.r128.I=-14.0\nlavfi.r128.true_peak=0.5\n"}
        (d / "reel.mp4").write_bytes(facts_file(says=says))
        await grant(env, "a")
        await import_project(env, settings)
        cut = {"base_revision": 1, "segments": [[0, 450]]}
        assert (await env.send("a", "POST", f"{P}/cuts", json=cut)).status_code == 200
        got = (await env.get("a", f"{P}/revisions/2/qa")).json()
        assert (got["asset_id"], got["status"]) == (None, "unknown")
        ask = {"revision": 2, "idempotency_key": "render-1"}
        assert (await env.send("a", "POST", f"{P}/renders", json=ask)).status_code == 202
        w = worker(settings, env.maker)
        await drain(w)
        got = (await env.get("a", f"{P}/revisions/2/qa")).json()
        checks = {c["id"]: c["status"] for c in got["checks"]}
        assert got["measured_at"] and got["asset_id"].startswith("export-")
        assert checks["readable"] == checks["loudness"] == checks["sound"] == "pass", got
        # Asking again finds the work done, and does it again only on request.
        r = await env.send("a", "POST", f"{P}/qa", json={"asset_id": got["asset_id"]})
        assert await drain(w) == 1 and r.status_code == 202

        # A damaged file is a result, not a failed job.
        d = make_folder(settings, folder="reel-2", project="reel-2")
        (d / "reel.mp4").write_bytes(facts_file(says=None))
        await import_project(env, settings, folder="reel-2")
        q = P.replace("reel-1", "reel-2")
        await env.send("a", "POST", f"{q}/qa", json={"asset_id": "video"})
        await drain(w)
        got = (await env.get("a", f"{q}/revisions/1/qa")).json()
        assert got["checks"][0] == {
            "id": "readable", "status": "fail", "at": [], "clips": [], "assets": [],
            "detail": "The file is damaged and stops playing.",
        }  # fmt: skip
