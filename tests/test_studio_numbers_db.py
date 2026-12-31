"""Numbers from outside, from the file to the answer, on PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.config import Settings
from app.studio import watch
from app.studio.settings import set_studio_settings
from tests.studio_helpers import API, BRAND, STUDIO, drain, grant, worker
from tests.test_finance_db import EnvFactory, make_env  # noqa: F401
from tests.test_studio_discovery import SLOT, campaign, write
from tests.test_studio_numbers import CURVE, told

pytestmark = pytest.mark.db


async def test_numbers_from_outside(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    tmp_path: Path,
) -> None:
    root, where, now = tmp_path / "campaign", tmp_path / "numbers", datetime.now(UTC)
    campaign(root)
    where.mkdir()
    studio = STUDIO.model_copy(
        update={"STUDIO_CONTENT_ROOTS": {BRAND: {"campaign": str(root)}},
                "STUDIO_NUMBERS_DIR": str(where)}
    )  # fmt: skip
    url = f"{API}/{BRAND}/results"
    async with make_env() as env:
        await grant(env, "a")
        set_studio_settings(studio)
        try:
            eye = watch.Watcher(studio, env.maker)
            await eye.once()
            await drain(worker(settings, env.maker, studio=studio))
            r = await env.get("a", url)
            assert r.status_code == 200, r.text
            nothing = r.json()
            assert (nothing["taken_at"], nothing["can_ask"]) == (None, False)
            (post,) = nothing["posts"]  # what the campaign itself wrote down; YouTube's is not out
            assert (post["platform"], post["metrics"]["views"]) == ("instagram", 144)
            assert "reach" not in post["metrics"] and post["earlier_at"] is None
            assert (await env.send("a", "POST", f"{url}/refresh")).status_code == 409

            write(where / f"{BRAND}.json", told(now - timedelta(minutes=10), views=200))
            write(where / "aquakart.json", told(now))
            write(where / "unknownbrand.json", told(now))
            await eye.once()
            d = (await env.get("a", url)).json()
            assert d["can_ask"] and d["asked_at"] is None and len(d["errors"]) == 1
            assert d["accounts"][0]["days"][0]["followers"] == 4
            (post,) = d["posts"]
            assert (post["metrics"]["views"], post["earlier"]["views"]) == (200, 144)
            assert post["readings"] == 2
            one = f"{API}/{BRAND}/content/{post['content_id']}"
            told_of = (await env.get("a", one)).json()["details"]["retention"]
            assert len(told_of["points"]) == len(CURVE)

            # Neither the look of every minute nor a scan takes it away again.
            write(root / "analytics" / f"{SLOT}-1h.json", {})
            await eye.once()
            r = await env.send("a", "POST", f"{API}/{BRAND}/content/scans",
                               json={"idempotency_key": "scan-again-1"})  # fmt: skip
            await drain(worker(settings, env.maker, studio=studio))
            item = (await env.get("a", one)).json()
            assert item["details"]["retention"] and len(item["readings"]) == 3

            assert (await env.send("b", "POST", f"{url}/refresh")).status_code == 404
            r = await env.send("a", "POST", f"{url}/refresh")
            assert r.status_code == 202, r.text
            assert (where / f"{BRAND}.ask").is_file()
            assert (await env.send("a", "POST", f"{url}/refresh")).status_code == 202
            assert (await env.get("a", url)).json()["asked_at"] is not None
            (where / f"{BRAND}.ask").unlink()
            write(where / f"{BRAND}.json", told(now, views=205, full=now.isoformat()))
            # also before the worker has looked at the new file
            assert (await env.send("a", "POST", f"{url}/refresh")).status_code == 409
            await eye.once()
            # an older file that comes back takes nothing away
            write(where / f"{BRAND}.json", told(now - timedelta(hours=3), views=1, errors=[]))
            await eye.once()
            d = (await env.get("a", url)).json()
            assert d["posts"][0]["metrics"]["views"] == 205 and len(d["errors"]) == 1
            assert d["errors"][0]["part"] == "posts"
            r = await env.send("a", "POST", f"{url}/refresh")
            assert (r.status_code, r.json()["detail"]["code"]) == (409, "just_read")

            (where / f"{BRAND}.json").write_bytes(b"{")
            await eye.once()
            assert (await env.get("a", url)).json()["posts"][0]["metrics"]["views"] == 205
        finally:
            set_studio_settings(None)
