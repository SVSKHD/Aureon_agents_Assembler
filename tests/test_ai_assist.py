"""Correction and extraction on the fast model (app/ai/assist.py): masking of personal data,
strict JSON, and the checks after the answer. Claude is a scripted fake."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from pydantic import SecretStr

from app.ai import assist
from app.ai.budget import MemoryUsageStore
from app.ai.gateway import ClaudeGateway
from app.core.config import Settings
from tests.fake_claude import FakeClaude, text_reply

KEY = "sk-ant-api03-" + "a" * 40
FAST = "claude-haiku-5-5"


def _gw(settings: Settings, *answers: Any) -> tuple[ClaudeGateway, FakeClaude]:
    fake = FakeClaude([text_reply(a if isinstance(a, str) else json.dumps(a)) for a in answers])
    s = settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)})
    return ClaudeGateway(s, MemoryUsageStore(), client=fake), fake


@pytest.mark.parametrize(
    "text",
    [
        "Customer: Ravi Kumar called from +91 98480 22338, email ravi@example.com.",
        "Mr. Rao and Mr. Iyer met at 10:30.",
        "nothing private here, 42 lots of XAUUSD",
        "ping ravi@example.com",
    ],
)
def test_mask_round_trips(text: str) -> None:
    m = assist.mask(text)
    assert m.restorable and assist.unmask(m.text, m.values) == text
    for value in m.values.values():
        assert value not in m.text


async def test_correct_restores_private_details_and_keeps_vocabulary(settings: Settings) -> None:
    answer = {"text": "Customer: [NAME_1] asked about Astra on XAUUSD at 3:30.", "notes": []}
    gw, fake = _gw(settings, answer)
    res = await assist.correct(
        gw,
        FAST,
        text="customer: Ravi Kumar askd about Astra on XAUUSD at 3:30",
        mode="correct",
        target_language=None,
        language_hint="mixed",
        vocabulary=["Astra", "XAUUSD", "Aureon"],
    )
    assert res.data["text"] == "Customer: Ravi Kumar asked about Astra on XAUUSD at 3:30."
    assert res.data["notes"] == [] and res.model == "claude-haiku-5-5"
    sent = fake.calls[0]
    assert sent["model"] == "claude-haiku-5-5" and "cache_control" not in sent
    user = sent["messages"][0]["content"]
    assert "Ravi" not in user and "[NAME_1]" in user and '"Astra"' in user
    assert "never change names, dates" in sent["system"][0]["text"]


async def test_correct_notes_lost_terms_numbers_and_tokens(settings: Settings) -> None:
    gw, _ = _gw(settings, {"text": "Mr. Someone bought gold at 2,500.", "notes": ["ok"]})
    res = await assist.correct(
        gw,
        FAST,
        text="Mr. Rao bought XAUUSD at 2,450",
        mode="refine",
        target_language=None,
        language_hint=None,
        vocabulary=["XAUUSD"],
    )
    notes = res.data["notes"]
    assert notes[0] == "ok"
    assert any("private details" in n for n in notes)
    assert any("XAUUSD" in n for n in notes) and any("2,450" in n for n in notes)


@pytest.mark.parametrize(
    "answer",
    ["not json at all", json.dumps({"text": 5}), json.dumps({"notes": []}), "{broken"],
)
async def test_invalid_model_output_is_refused(settings: Settings, answer: str) -> None:
    gw, _ = _gw(settings, answer)
    with pytest.raises(assist.InvalidOutput) as info:
        await assist.correct(
            gw,
            FAST,
            text="hi",
            mode="correct",
            target_language=None,
            language_hint=None,
            vocabulary=[],
        )
    assert info.value.code == "invalid_model_output" and info.value.status == 502


async def test_fenced_json_is_accepted(settings: Settings) -> None:
    gw, _ = _gw(settings, '```json\n{"text": "Hello.", "notes": []}\n```')
    res = await assist.correct(
        gw,
        FAST,
        text="hello",
        mode="correct",
        target_language=None,
        language_hint=None,
        vocabulary=[],
    )
    assert res.data["text"] == "Hello."


async def test_extract_grounds_dates_projects_and_dependencies(settings: Settings) -> None:
    text = (
        "Tomorrow at 10:00 call Mr. Rao about the Jenkins migration for Astra. "
        "Then write the release notes. Also migrate Jenkins."
    )
    answer = {
        "tasks": [
            {
                "title": "Call Mr. [NAME_1]",
                "project_id": "p1",
                "date": "2026-12-23",
                "time": "10:00",
                "reminder": {"date": "2026-12-23", "time": "09:45"},
                "source_quote": "Tomorrow at 10:00 call Mr. [NAME_1]",
                "depends_on": [0, 3],
            },
            {
                "title": "Write release notes",
                "project_id": "nope",
                "date": "2026-12-24",
                "source_quote": "invented words",
                "depends_on": [0, 1, -1],
            },
            {"title": "Migrate Jenkins", "date": "2026-02-30", "source_quote": "migrate Jenkins"},
        ],
        "notes": [{"title": "Context", "markdown": "## Summary\nJenkins for Astra."}],
        "questions": [],
    }
    gw, fake = _gw(settings, answer)
    res = await assist.extract(
        gw,
        FAST,
        text=text,
        source="voice",
        today=date(2026, 12, 22),
        timezone="Asia/Kolkata",
        projects=[("p1", "Astra")],
        vocabulary=["Jenkins"],
    )
    t0, t1, t2 = res.data["tasks"]
    assert t0["title"] == "Call Mr. Rao" and t0["project_id"] == "p1"
    assert (t0["date"], t0["time"]) == ("2026-12-23", "10:00") and t0["depends_on"] == []
    assert t0["reminder"] == {"date": "2026-12-23", "time": "09:45"}
    assert t1["project_id"] is None and t1["depends_on"] == [0]
    assert t1["date"] is None  # not traceable to the text: dropped and asked
    assert t2["date"] is None  # not a real date
    assert res.data["questions"] == ["When should “Write release notes” be done?"]
    assert res.data["notes"][0]["markdown"].startswith("## Summary")
    user = fake.calls[0]["messages"][0]["content"]
    assert "Today: 2026-12-22 (Tuesday)" in user and "Rao" not in user
    assert "Never invent or guess a date" in fake.calls[0]["system"][0]["text"]


async def test_extract_rejects_bad_shapes(settings: Settings) -> None:
    bad = {"tasks": [{"title": "x", "time": "25:99"}], "notes": [], "questions": []}
    gw, _ = _gw(settings, bad)
    with pytest.raises(assist.InvalidOutput):
        await assist.extract(
            gw,
            FAST,
            text="x",
            source="message",
            today=date(2026, 12, 22),
            timezone="UTC",
            projects=[],
            vocabulary=[],
        )
