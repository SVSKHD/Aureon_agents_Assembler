"""Motion graphics made of HTML, through the API and the worker. What the browser really draws is
tested in tests/test_studio_motion.py."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.api.v1.studio_editor import MAX_OPEN_LONG
from app.core.config import Settings
from app.studio import motion
from app.studio.engine import Engine
from app.studio.settings import set_studio_settings
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    drain,
    facts_file,
    grant,
    import_project,
    make_folder,
    timeline_v4,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
P = f"{API}/{BRAND}/projects/reel-1"
PAGE = "<div data-composition-id=main data-duration=2><b data-var=word></b></div>"
ASK: dict[str, Any] = {"name": "Myth", "html": PAGE, "values": {"word": "Water"}}


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def refused(env: Env, status: int, code: str, body: dict[str, Any], who: str = "a") -> None:
    r = await env.send(who, "POST", f"{P}/motions", json=body)
    assert r.status_code == status and r.json()["detail"]["code"] == code, r.text


async def test_a_graphic_is_drawn_once_and_can_be_corrected(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        make_folder(settings, timeline=timeline_v4())
        await grant(env, "a")
        await grant(env, "b", caps=["view"])
        await import_project(env, settings)

        # Switched off (the default): nothing is queued, and the list says so.
        await refused(env, 409, "motion_disabled", ASK)
        assert (await env.get("a", f"{P}/motions")).json() == {"enabled": False, "items": []}

        drawn: list[dict[str, Any]] = []

        async def isolated(_run: Any, page: dict[str, Any], out: Path, _on_frame: Any) -> None:
            drawn.append(page)
            w, h = page["width"], page["height"]
            video = facts_file(frames=page["frames"], width=w, height=h, audio=None)
            await asyncio.to_thread(out.write_bytes, video)

        monkeypatch.setattr(motion, "maker", lambda *_: Engine("v1", {}))
        monkeypatch.setattr(motion, "isolated", isolated)
        w = worker(settings, env.maker)

        async def make(body: dict[str, Any]) -> str:
            r = await env.send("a", "POST", f"{P}/motions", json=body)
            assert r.status_code == 202, r.text
            await drain(w)
            job = (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()
            assert job["status"] == "succeeded", job
            return str(job["result"]["asset_id"])

        first = await make(ASK)
        assert drawn[0]["frames"] == 60 and drawn[0]["size"] == (1080, 1920)  # the project's size
        assert await make(ASK) == first and len(drawn) == 1  # the same file, nothing drawn
        second = await make({**ASK, "values": {"word": "Air"}, "seconds": 1})
        assert second != first and drawn[1]["frames"] == 30

        got = (await env.get("b", f"{P}/motions")).json()
        assert got["enabled"] and [i["asset_id"] for i in got["items"]] == [second, first]
        assert "html" not in got["items"][0] and got["items"][0]["seconds"] == 1
        one = (await env.get("b", f"{P}/motions/{first}")).json()
        assert one["html"] == PAGE and one["values"] == {"word": "Water"}
        assert (await env.get("a", f"{P}/motions/nothing-here")).status_code == 404

        # Who may only look draws nothing; another brand's address shows nothing.
        r = await env.send("b", "POST", f"{P}/motions", json=ASK)
        assert r.status_code == 403
        assert (await env.get("a", f"{API}/svskhd/projects/reel-1/motions")).status_code in (
            403, 404,
        )  # fmt: skip

        # What cannot be drawn is refused before it is queued.
        far = PAGE + "<script src=https://a.b/c.js></script>"
        await refused(env, 422, "invalid_motion", {**ASK, "html": far})
        await refused(env, 422, "invalid_motion", {**ASK, "width": 1081})
        assert len(drawn) == 2

        # Slow work waits in a short line, so that exports are not kept out for hours.
        for n in range(MAX_OPEN_LONG):
            r = await env.send(
                "a", "POST", f"{P}/motions", json={**ASK, "values": {"word": str(n)}}
            )
            assert r.status_code == 202, r.text
        await refused(env, 429, "queue_full", {**ASK, "values": {"word": "one more"}})
