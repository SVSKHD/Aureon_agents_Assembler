"""What a production folder says about its schedule (app/studio/campaign.py)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.studio import campaign as c
from tests.test_studio_discovery import write

SLOT = "2027-01-02-0600"
AT = datetime(2027, 1, 2, 0, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("said", "state", "note"),
    [
        ({}, "waiting", None),
        ({"state": "pending", "blocked": "no file at /home/x/y.json yet"}, "waiting",
         "no file at … yet"),
        ({"state": "pending", "publish_sent": "2027-01-02T06:00:00+05:30"}, "confirming", None),
        ({"state": "published"}, "confirming", None),
        ({"state": "uploaded"}, "uploaded", None),
        ({"state": "uploaded", "scheduled": "2027-01-02T01:00:00Z"}, "scheduled", None),
        ({"state": "verified", "published_at": "2027-01-02T00:30:09+0000"}, "published", None),
        # Without a time nobody saw it.
        ({"state": "verified"}, "unverified", None),
        ({"state": "failed", "error": "HTTP 400 " + "k" * 40}, "failed", "HTTP 400 …"),
        ({"state": "something new"}, "waiting", None),
    ],
)  # fmt: skip
def test_the_publishers_words(said: dict[str, Any], state: str, note: str | None) -> None:
    p = c.post("youtube", said, AT)
    assert (p["state"], p["note"]) == (state, note)
    own = said.get("scheduled")
    assert p["at"] == ("2027-01-02T01:00:00+00:00" if own else AT.isoformat())


def test_a_reel_can_have_its_own_time_on_one_platform(tmp_path: Path) -> None:
    write(tmp_path / "plan.json", {"timezone": "Asia/Kolkata", "slots": {SLOT: {"topic": "A"}}})
    write(tmp_path / "state/times.json", {SLOT: {"youtube": {"at": "2027-01-02T07:30"}}})
    said = c.read(tmp_path)
    assert said is not None
    rec = said.records[f"reels/{SLOT}"]
    assert rec.at == AT and rec.stage is None
    assert [p["at"] for p in rec.posts] == [AT.isoformat(), "2027-01-02T02:00:00+00:00"]


def test_strange_files_are_survived(tmp_path: Path) -> None:
    assert c.read(tmp_path) is None
    write(tmp_path / "plan.json", b"[[[")
    assert c.read(tmp_path) is None
    odd = {"topic": "B", "part": -1, "series": "S"}
    slots = {SLOT: 5, "../up": {}, "2027-99-99-9999": odd}
    write(tmp_path / "plan.json", {"timezone": "../etc", "slots": slots})
    write(tmp_path / f"state/{SLOT}.json", {"instagram": [], "youtube": {"state": {}, "url": 3}})
    write(tmp_path / "state/production.json", {"reels": {SLOT: ["x"]}, "buffer_hours": "many"})
    said = c.read(tmp_path)
    assert said is not None and set(said.records) == {f"reels/{SLOT}", "reels/2027-99-99-9999"}
    assert said.records["reels/2027-99-99-9999"].posts == []
    assert said.status["buffer_hours"] is None


def test_a_planning_record_gives_its_own_time(tmp_path: Path) -> None:
    rec = c.Record("")
    c.from_project({"title": "[Approved] Rows", "status": "approved", "platforms": ["youtube", "x"],
                    "scheduled_at": "2027-01-02T06:00:00+05:30"}, rec)  # fmt: skip
    assert (rec.title, rec.stage, rec.at) == ("Rows", "approved", AT)
    assert [p["platform"] for p in rec.posts] == ["youtube"]


def test_the_render_queue_never_says_more_than_it_knows(tmp_path: Path) -> None:
    assert c.queue(tmp_path, "svskhd") is None
    base, now = tmp_path / "queues" / "svskhd", 1_798_650_000.0
    (base / "pending").mkdir(parents=True)
    assert c.queue(tmp_path, "svskhd", now)["state"] == "idle"  # type: ignore[index]
    write(base / "active" / f"1798640000.5-edit-{SLOT}.json", {
        "argv": ["bash", f"/home/x/reels/{SLOT}/job.sh"], "env": {"KEY": "v"}})  # fmt: skip
    write(base / "active" / "notes.json", {})

    def said(**beat: Any) -> dict[str, Any]:
        write(tmp_path / "run/svskhd.json", beat)
        return c.queue(tmp_path, "svskhd", now) or {}

    q = said(beat=now - 5, state="shared", left=12)
    assert (q["state"], q["pictures_left"]) == ("working", 12)
    assert [(j["id"], j["reel"]) for j in q["active"]] == [(f"edit-{SLOT}", SLOT)]
    assert said(beat=now - 5, state="pause", left=-1)["pictures_left"] is None
    assert said(beat=now - 5, state="pause")["state"] == "paused"
    assert said(beat=now - 900, state="full", left=12) | {"active": 0} == {
        "state": "silent", "active": 0, "pending": [], "failed": [], "pictures_left": None,
        "seen_at": datetime.fromtimestamp(now - 900, UTC).isoformat(),
    }  # fmt: skip


def test_a_link_is_not_read(tmp_path: Path) -> None:
    write(tmp_path / "real.json", {"slots": {SLOT: {}}})
    os.symlink(tmp_path / "real.json", tmp_path / "plan.json")
    assert c.read(tmp_path) is None
