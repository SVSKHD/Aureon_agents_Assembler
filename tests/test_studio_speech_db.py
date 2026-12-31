"""Word times through the API and the worker; the recogniser itself is replaced here."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.studio import speech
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
W = f"{API}/{BRAND}/projects/reel-1/assets/video/words"


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def refused(env: Env, how: str, status: int, code: str, body: dict[str, Any]) -> None:
    r = await env.send("a", how, W, json=body)
    assert r.status_code == status and r.json()["detail"]["code"] == code, r.text


async def test_words_are_heard_given_and_read(
    make_env: EnvFactory, settings: Settings, tmp_path: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    async with make_env() as env:
        d = make_folder(settings, timeline=timeline_v4())
        (d / "reel.mp4").write_bytes(facts_file(seconds=10.0))
        await grant(env, "a")
        await grant(env, "b", caps=["view"])
        await import_project(env, settings)
        none = {"hears": [], "words": None, "language": None, "source": None, "script": False,
                "made_at": None}  # fmt: skip
        assert (await env.get("b", W)).json() == none
        await refused(env, "POST", 409, "speech_disabled", {"language": "en"})

        folder = tmp_path / "speech"
        (folder / "models" / "any").mkdir(parents=True)
        (folder / "models" / "any" / "model.bin").write_bytes(b"x")
        (folder / "site").mkdir()
        on = STUDIO.model_copy(update={"STUDIO_SPEECH_DIR": str(folder)})
        set_studio_settings(on)
        seen: list[list[str]] = []

        async def listen(_s: Any, argv: list[str], *, on_progress: Any, **_: Any) -> None:
            seen.append(argv)
            on_progress({"out_time_us": "5000000", "progress": "continue"})
            said = [["Hello", 0.5, 0.9, 0.9], ["markus", 1.0, 1.4, 0.6]]
            text = json.dumps({"language": "en", "words": said})
            Path(argv[-1]).write_text(text)  # noqa: ASYNC240

        monkeypatch.setattr(speech, "run_tool", listen)
        r = await env.send("a", "POST", W, json={"script": "Hello Marcus!"})
        assert r.status_code == 202, r.text
        await drain(worker(settings, env.maker, studio=on))
        job = (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()
        assert job["status"] == "succeeded", job
        assert job["result"] == {"asset_id": "video", "words": 2, "language": "en"}
        assert seen[0][-3] == "-"  # no language was given: it is recognised
        got = (await env.get("b", W)).json()
        assert got["words"] == [["Hello", 0.5, 0.9, 0.9], ["Marcus!", 1.0, 1.4, 0.6]]
        assert got["source"] == "heard" and got["script"] and got["hears"] == ["any"]
        await refused(env, "POST", 409, "words_exist", {})  # not by accident a second time

        # Words from the production take their place, and keep away from the end of the file.
        given = {"language": "en", "words": [["Hi", 0, 1, 1], ["all", 9.5, 30, 1]]}
        r = await env.send("a", "PUT", W, json=given)
        assert r.status_code == 200 and r.json()["words"][1] == ["all", 9.5, 10.0, 1]
        assert r.json()["source"] == "given"
        # Given while the server was still listening: they stay.
        r = await env.send("a", "POST", W, json={"again": True})
        assert r.status_code == 202, r.text
        assert (await env.send("a", "PUT", W, json=given)).status_code == 200
        await drain(worker(settings, env.maker, studio=on))
        job = (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()
        assert job["status"] == "succeeded" and job["result"]["kept"], job
        assert (await env.get("b", W)).json()["source"] == "given"
        backwards = {"language": "en", "words": [["Hi", 2, 1, 1]]}
        assert (await env.send("a", "PUT", W, json=backwards)).status_code == 422
        assert (await env.send("b", "PUT", W, json=given)).status_code == 403
        other = W.replace("/video/", "/nothing/")
        assert (await env.get("a", other)).status_code == 404
        # The words belong to the file; nothing else of the project changed.
        assert (await env.get("a", f"{API}/{BRAND}/projects/reel-1")).json()[
            "current_revision"
        ] == 1
