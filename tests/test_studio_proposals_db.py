"""Edits for one scene suggested by Claude (docs/54-studio.md). The gateway is a stand-in; the check
of its answer, the revision and the parts are real."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.ai.gateway import BudgetRefused, ClaudeGateway
from app.ai.pricing import TokenUsage
from app.core.config import Settings
from app.studio.creative_delivery import example_timeline
from app.studio.settings import set_studio_settings
from tests.studio_helpers import API, BRAND, STUDIO, grant, import_project, make_folder
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
P = f"{API}/{BRAND}/projects/reel-1"
WISH = {"revision": 1, "scene_id": "hook", "instructions": "A calmer title"}

# letters that the gateway counts six times
TELUGU = {"instructions": 'శీర్షికను "నెమ్మదిగా" చేయండి'}


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO.model_copy(update={"STUDIO_TEXT_BUDGET_USD": Decimal(5)}))
    yield
    set_studio_settings(None)


class Gateway:
    configured = True
    settings = SimpleNamespace(AI_MAX_OUTPUT_TOKENS=8000)

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answer: Any = None

    async def call(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if isinstance(self.answer, Exception):
            raise self.answer
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return SimpleNamespace(
            text=text,
            message=SimpleNamespace(model="m"),
            cost_usd=Decimal("0.02"),
            tokens=TokenUsage(input_tokens=900, output_tokens=120, cache_read_tokens=100),
        )


async def _setup(env: Env, settings: Settings) -> Gateway:
    t = example_timeline(BRAND, "reel-1")
    for c in t["clips"]:
        if c.get("assetId"):
            c["assetId"] = "cover"
    t["tracks"].append({**t["tracks"][1], "id": "fixed", "name": "Fixed", "locked": True})
    title = next(c for c in t["clips"] if c["id"] == "hook-title")
    t["clips"].append({**title, "id": "hook-fixed", "trackId": "fixed"})
    make_folder(settings, timeline=t)
    await grant(env, "a")
    await grant(env, "b", caps=["view"])
    await import_project(env, settings)
    env.app.state.ai = ai = Gateway()
    return ai


def _says(*edits: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"summary": "Calmer.", "new_media": None, "edits": list(edits), **more}


def _set(cid: str = "hook-title", **changes: Any) -> dict[str, Any]:
    return {"op": "clip.set", "id": cid, "changes": changes}


async def _ask(env: Env, code: str | None = None, **body: Any) -> Any:
    r = await env.send("a", "POST", f"{P}/edit-proposals", json=WISH | body)
    if code is None:
        assert r.status_code == 200, r.text
        return r.json()
    assert r.json()["detail"]["code"] == code, r.text
    return r.json()["detail"]["message"]


async def test_a_proposal_saves_nothing_until_a_person_applies_it(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        ai = await _setup(env, settings)
        r = await env.send("b", "POST", f"{P}/edit-proposals", json=WISH)
        assert r.status_code == 403 and ai.calls == []
        ai.answer = "Here:\n" + json.dumps(_says(_set(text="Slowly", style={"weight": 500})))
        got = await _ask(env)
        assert got["changed_parts"] == ["scene:hook"]
        assert got["kept_parts"] == ["scene:explanation"]  # every clip is silent
        assert (got["frames_before"], got["frames_after"], got["cost_usd"]) == (900, 900, "0.02")
        assert (got["input_tokens"], got["output_tokens"]) == (1000, 120)
        assert ai.calls[0]["budget"] == "studio"
        sent = ai.calls[0]["messages"][0]["content"]
        assert "hook-title" in sent and "explanation-title" not in sent  # only this scene
        assert await env.sql("SELECT count(*) FROM studio.revisions") == [(1,)]

        body = {"base_revision": got["base_revision"], "edits": got["edits"]}
        r = await env.send("a", "POST", f"{P}/edits", json=body)
        assert r.status_code == 200 and r.json()["revision"]["number"] == 2, r.text
        assert r.json()["changed_parts"] == ["scene:hook"] and len(ai.calls) == 1
        clips = (await env.get("a", f"{P}/revisions/2/clips?scene_id=hook")).json()["items"]
        title = next(c for c in clips if c["id"] == "hook-title")
        assert (title["text"], title["style"]["weight"], title["style"]["size"]) == (
            "Slowly", 500, 7,
        )  # fmt: skip
        # The same proposal does not fit the newer revision, and an old one is not worth paying for.
        r = await env.send("a", "POST", f"{P}/edits", json=body)
        assert r.json()["detail"]["code"] == "revision_conflict"
        await _ask(env, "revision_conflict")
        assert len(ai.calls) == 1


async def test_an_answer_outside_the_scene_is_thrown_away(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        ai = await _setup(env, settings)
        extra = {"trackId": "text", "track": "text", "sceneId": "explanation", "id": "new"}
        for edit, why in (
            (_set("explanation-title", text="x"), "something else"),
            (_set("hook-fixed", text="x"), "locked"),
            (_set(sceneId="explanation"), "moves"),
            (_set(trackId="fixed"), "moves"),
            (_set(trackId=["fixed"]), "missing track"),
            (_set(start=400), "after its scene"),
            (_set(blink=True), "could not open"),
            (_set("hook-picture", assetId="nothing"), "not registered"),
            ({"op": "clip.add", "clip": extra}, "none was asked for"),
            ({"op": "timeline.set", "changes": {"fps": 60}}, "something else"),
            ({"op": "scene.remove", "id": "hook"}, "something else"),
        ):
            ai.answer = _says(edit)
            assert why in await _ask(env, "proposal_refused"), edit
        ai.answer = _says(_set("hook-picture", volume=0))
        await _ask(env, "proposal_refused", clip_ids=["hook-title"])
        ai.answer = "I cannot do that."
        await _ask(env, "ai_failed")
        ai.answer = BudgetRefused("used up")
        await _ask(env, "budget_exceeded")

        n = len(ai.calls)  # these cost nothing
        await _ask(env, "scene_not_found", scene_id="nowhere")
        await _ask(env, "clip_not_found", clip_ids=["explanation-title"])
        set_studio_settings(STUDIO)
        await _ask(env, "texts_disabled")
        assert len(ai.calls) == n
        assert await env.sql("SELECT count(*) FROM studio.revisions") == [(1,)]


async def test_a_longer_scene_and_missing_media_are_named(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        ai = await _setup(env, settings)
        longer = {"op": "scene.set", "id": "hook", "changes": {"duration": 500}}
        ai.answer = _says(longer, _set(duration=500), new_media="A picture of a gym")
        got = await _ask(env)
        assert (got["frames_before"], got["frames_after"]) == (900, 950)
        assert got["new_media"] == "A picture of a gym"
        ai.answer = _says()
        got = await _ask(env)
        assert got["edits"] == [] == got["changed_parts"]


async def test_no_edit_leaves_a_project_its_editor_cannot_open(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await _setup(env, settings)
        body: dict[str, Any] = {"base_revision": 1, "edits": [_set(style=None), _set(style={})]}
        r = await env.send("a", "POST", f"{P}/edits", json=body)
        assert r.json()["detail"]["code"] == "invalid_timeline", r.text
        assert "style" in r.json()["detail"]["message"]
        t = (await env.get("a", f"{P}/revisions/1")).json()["timeline"]
        t["scenes"][0]["transition"] = {"type": "teleport", "frames": 3}
        r = await env.send("a", "POST", f"{P}/revisions", json={"base_revision": 1, "timeline": t})
        assert "scenes/0/transition/type" in r.json()["detail"]["message"], r.text


async def test_only_the_chosen_frames_may_change(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        ai = await _setup(env, settings)
        clip = (await env.get("a", f"{P}/revisions/1/clips?scene_id=hook")).json()["items"]
        title = next(c for c in clip if c["id"] == "hook-title")
        start, end = title["start"], title["start"] + title["duration"]
        part = [start + 10, start + 20]
        key = {"prop": "scale", "easing": "linear"}
        size = title["transform"]["scale"]
        inside = [
            key | {"frame": 9, "value": size}, key | {"frame": 12, "value": size * 1.1},
            key | {"frame": 20, "value": size},
        ]  # fmt: skip
        own = [k for k in title.get("keyframes") or [] if k["prop"] != "scale"]

        ai.answer = _says(_set(keyframes=[*own, *inside]))
        got = await _ask(env, frames=part)
        assert got["changed_parts"] == ["scene:hook"]
        assert f'"frames": [{part[0]}, {part[1]}]' in ai.calls[0]["messages"][0]["content"]

        late = {**title, "id": "late", "start": part[0], "duration": end - part[0]}
        for bad in (
            _set(keyframes=[*own, key | {"frame": 2, "value": 2}]),
            _set(keyframes=[*own, *inside[1:]]),  # its first key would hold backwards
            _set(keyframes=[*own, *inside[:2]]),  # and its last one forwards
            _set(text="Everywhere"),
            _set(start=start + 5, duration=title["duration"] - 5),
            {"op": "clip.remove", "id": "hook-title"},
            {"op": "clip.add", "clip": late},
            {"op": "scene.set", "id": "hook", "changes": {"name": "Other"}},
        ):
            ai.answer = _says(bad)
            await _ask(env, "proposal_refused", frames=part)

        ai.calls.clear()
        away = next(c for c in clip if c["id"] == "hook-title")["start"]
        if away:  # a chosen layer that is not seen there costs nothing
            await _ask(env, "nothing_in_range", frames=[0, away], clip_ids=["hook-title"])
        await _ask(env, "range_outside", frames=[0, 100_000])
        r = await env.send("a", "POST", f"{P}/edit-proposals", json=WISH | {"frames": [9, 9]})
        assert r.status_code == 422 and ai.calls == []


async def test_the_estimate_is_free_and_not_below_what_is_set_aside(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        ai = await _setup(env, settings)
        url = f"{P}/edit-proposals/estimate"
        ai.settings = settings  # type: ignore[assignment]
        r = await env.send("a", "POST", url, json=WISH | TELUGU)
        assert r.status_code == 200, r.text
        got = r.json()
        ai.answer = _says()
        await _ask(env, None, **TELUGU)
        call = ai.calls[0]

        class Kept(Exception):
            pass

        kept: list[Decimal] = []

        async def reserve(*_: Any, estimate: Decimal, **__: Any) -> None:
            kept.append(estimate)
            raise Kept

        real = ClaudeGateway(settings, SimpleNamespace(reserve=reserve), client=object())  # type: ignore
        with pytest.raises(Kept):
            await real.call(**call)
        assert Decimal(got["max_cost_usd"]) == kept[0] > 0
        assert got["max_output_tokens"] == call["max_tokens"] and len(ai.calls) == 1
        assert (await env.send("b", "POST", url, json=WISH)).status_code == 403
        set_studio_settings(STUDIO)  # paid answers switched off
        r = await env.send("a", "POST", url, json=WISH)
        assert r.json()["detail"]["code"] == "texts_disabled"
