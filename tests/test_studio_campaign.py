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
        ({"state": "pending", "upload_sent": "2027-01-02T00:20:00Z"}, "sending", None),
        ({"state": "ready"}, "sending", None),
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
    said = c.read(tmp_path, "svskhd")
    assert said is not None
    rec = said.records[f"reels/{SLOT}"]
    assert rec.at == AT and rec.stage is None
    assert [p["at"] for p in rec.posts] == [AT.isoformat(), "2027-01-02T02:00:00+00:00"]


def test_strange_files_are_survived(tmp_path: Path) -> None:
    assert c.read(tmp_path, "svskhd") is None
    write(tmp_path / "plan.json", b"[[[")
    with pytest.raises(c.Unreadable):  # perhaps it is being written; nothing is concluded
        c.read(tmp_path, "svskhd")
    odd = {"topic": "B", "part": -1, "series": "S"}
    slots = {SLOT: 5, "../up": {}, "2027-99-99-9999": odd}
    write(tmp_path / "plan.json", {"timezone": "../etc", "slots": slots})
    write(tmp_path / f"state/{SLOT}.json", {"instagram": [], "youtube": {"state": {}, "url": 3}})
    write(tmp_path / "state/production.json", {"reels": {SLOT: ["x"]}, "buffer_hours": "many"})
    said = c.read(tmp_path, "svskhd")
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
    assert said(beat=1e300)["seen_at"] is None and said(beat=-1e300)["seen_at"] is None
    assert said(beat=now - 5, state="pause")["state"] == "paused"
    assert said(beat=now - 900, state="full", left=12) | {"active": 0} == {
        "state": "silent", "active": 0, "pending": [], "failed": [], "pictures_left": None,
        "seen_at": datetime.fromtimestamp(now - 900, UTC).isoformat(),
    }  # fmt: skip


def test_a_link_is_not_read(tmp_path: Path) -> None:
    write(tmp_path / "real.json", {"slots": {SLOT: {}}})
    os.symlink(tmp_path / "real.json", tmp_path / "plan.json")
    with pytest.raises(c.Unreadable):
        c.read(tmp_path, "svskhd")


def test_a_backup_takes_the_posts_of_the_reel_it_replaces(tmp_path: Path) -> None:
    slots = {SLOT: {"topic": "[Replaced by backup-1] Rows"}, "backup-1": {"topic": "Legs"},
             "backup-2": {"topic": "Arms"}}  # fmt: skip
    write(tmp_path / "plan.json", {"slots": slots})
    stages = {SLOT: "replaced by backup-1", "backup-1": "used", "backup-2": "completed"}
    write(tmp_path / "state/production.json", {"reels": stages})
    write(tmp_path / "state/backup-used.json", {SLOT: "backup-1"})
    write(tmp_path / f"state/{SLOT}.json",
          {"instagram": {"state": "verified", "published_at": AT.isoformat()}})  # fmt: skip
    write(tmp_path / f"reels/{SLOT}/project.json", {"scheduled_at": AT.isoformat()})
    said = c.read(tmp_path, "svskhd")
    assert said is not None
    old, new, spare = (said.records[f"reels/{n}"] for n in (SLOT, "backup-1", "backup-2"))
    assert (old.title, old.stage, old.posts, old.slot) == ("Rows", "replaced", [], None)
    assert (new.title, new.stage, new.at, new.slot) == ("Legs", "scheduled", AT, SLOT)
    assert [p["state"] for p in new.posts] == ["published", "waiting"]
    assert (spare.at, spare.posts, spare.details["backup"]) == (None, [], True)


def test_a_reel_that_is_drawn_again_keeps_its_slot(tmp_path: Path) -> None:
    """Its finished version waits in old-<slot> and is posted unless the new one is ready."""
    write(tmp_path / "plan.json", {"slots": {SLOT: {"topic": "Rows"}}})
    write(tmp_path / "state/production.json", {"reels": {SLOT: "approved"}})
    write(tmp_path / "state/backup-used.json", {SLOT: f"old-{SLOT}"})
    write(tmp_path / f"state/production/{SLOT}.json", {"stage": "rendering"})

    def reel(**state: Any) -> c.Record:
        write(tmp_path / f"state/{SLOT}.json", state)
        said = c.read(tmp_path, "svskhd")
        assert said is not None and set(said.records) == {f"reels/{SLOT}"}
        return said.records[f"reels/{SLOT}"]

    rec = reel()
    assert (rec.stage, rec.at, rec.slot) == ("completed", AT, SLOT)
    assert [p["state"] for p in rec.posts] == ["waiting", "waiting"]
    assert rec.details["work"]["step"] == "rendering" and "backup" not in rec.details
    assert rec.details["redrawn"] is True
    seen = {"state": "verified", "published_at": AT.isoformat()}
    assert reel(youtube=seen).stage == "scheduled"
    assert reel(youtube=seen, instagram=seen).stage == "published"
    write(tmp_path / "state/backup-used.json", {SLOT: "old-2027-01-03-0600"})  # another reel's
    assert reel().stage == "replaced"


def test_an_unreadable_state_is_not_an_answer(tmp_path: Path) -> None:
    write(tmp_path / "plan.json", {"slots": {SLOT: {"topic": "A"}, "2027-01-03-0600": {}}})
    write(tmp_path / f"state/{SLOT}.json", b'{"instagram": {"sta')
    said = c.read(tmp_path, "svskhd")
    assert said is not None and said.unread == {f"reels/{SLOT}"}
    assert set(said.records) == {"reels/2027-01-03-0600"}


def test_another_brands_reel_and_private_words_stay_out(tmp_path: Path) -> None:
    slots = {SLOT: {"topic": "A\u0000\ud800", "note": "see /srv/x, access_token=abc IGQVJabcdefgh"},
             "2027-01-03-0600": {"topic": "B"}}  # fmt: skip
    write(tmp_path / "plan.json", {"slots": slots})
    write(tmp_path / "reels/2027-01-03-0600/project.json", {"brand": "Other"})
    said = c.read(tmp_path, "svskhd")
    assert said is not None and set(said.records) == {f"reels/{SLOT}"}
    rec = said.records[f"reels/{SLOT}"]
    assert rec.title == "A?" and rec.details["note"] == "see …, … …"


def test_a_picture_is_finished_only_with_its_file(tmp_path: Path) -> None:
    write(tmp_path / "plan.json", {"slots": {SLOT: {}}})
    for n in ("2027-01-02-0800", "2027-01-03-0800", "2027-01-04-0800"):
        write(tmp_path / f"images/{n}/caption.txt", b"x")
    write(tmp_path / "images/2027-01-03-0800/image.jpg", b"x")
    write(tmp_path / "state/images/2027-01-04-0800.json", {"state": "missed"})
    said = c.read(tmp_path, "svskhd")
    assert said is not None
    stages = [said.records[f"images/2027-01-0{d}-0800"].stage for d in (2, 3, 4)]
    assert stages == ["planned", "completed", None]
