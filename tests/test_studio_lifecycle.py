"""Where every video stands: one set of words for two programs."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.models.studio import (
    StudioApproval,
    StudioContentItem,
    StudioProject,
    StudioPublication,
    StudioRevision,
)
from app.studio import lifecycle

NOW = datetime(2026, 12, 31, 6, tzinfo=UTC)


def item(stage: str | None = "completed", *states: tuple[str, str], **more: Any) -> Any:
    schedule = [
        {"platform": p, "state": s, "at": NOW.isoformat(), "url": f"https://x/{p}", "note": None,
         "published_at": NOW.isoformat() if s == "published" else None}
        for p, s in states
    ]  # fmt: skip
    base = {"id": uuid.uuid4(), "source_key": "campaign:reels/a", "title": "A", "stage": stage,
            "schedule": schedule, "posts": [], "files": [], "synced": {}, "scheduled_at": NOW,
            "last_seen_at": NOW}  # fmt: skip
    return StudioContentItem(**{**base, **more})


def project(
    *, finished: bool = True, busy: tuple[str, ...] = (), approved: bool = False,
    posts: tuple[tuple[str, str], ...] = (), content: Any = None, edited: bool = False,
    caption: str = "", cover: str | None = None, sent_revision: int | None = None, **more: Any,
) -> lifecycle.Entry:  # fmt: skip
    p = StudioProject(
        **{"id": "p", "brand_id": "b", "state": "active", "current_revision": 3, "updated_at": NOW,
           "review": None, **more}
    )  # fmt: skip
    r = StudioRevision(
        number=3,
        title="P",
        caption=caption,
        render_required=edited,
        video_asset_id="v",
        cover_asset_id=None,
    )
    old = uuid.uuid4()
    sent = [
        StudioPublication(
            approval_id=old,
            platform=k, status=s, account_id=uuid.uuid4(), publish_at=NOW, permalink=None,
            published_at=NOW if s == "published" else None, error=None,
        )
        for k, s in posts
    ]  # fmt: skip
    return lifecycle.from_project(
        p, r, finished=finished, busy=set(busy), posts=sent, item=content, cover=cover,
        versions={old: sent_revision} if sent_revision else None,
        approval=StudioApproval(id=uuid.uuid4(), revision=3) if approved else None,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("states", "stage"),
    [
        ((), None),
        (("published", "published"), "published"),
        (("published", "scheduled"), "partly_published"),
        (("published", "failed"), "partly_published"),
        (("failed", "scheduled"), "failed"),
        (("unconfirmed", "failed"), "unconfirmed"),
        (("publishing", "scheduled"), "publishing"),
        (("scheduled",), "scheduled"),
    ],
)
def test_platforms_together(states: tuple[str, ...], stage: str | None) -> None:
    assert lifecycle.together(states) == stage


@pytest.mark.parametrize(
    ("given", "stage"),
    [
        (item("published", ("instagram", "published"), ("youtube", "published")), "published"),
        (item("scheduled", ("instagram", "waiting"), ("youtube", "scheduled")), "scheduled"),
        (item("scheduled", ("instagram", "published"), ("youtube", "waiting")), "partly_published"),
        (item("scheduled", ("instagram", "confirming"), ("youtube", "scheduled")), "publishing"),
        (item("completed", ("instagram", "failed"), ("youtube", "waiting")), "failed"),
        (item("completed", ("instagram", "unverified")), "unconfirmed"),
        (item("approved", ("instagram", "waiting")), "draft"),
        (item("rendering", ("instagram", "waiting")), "rendering"),
        (item("replaced"), "archived"),
        (item("completed"), "approved"),  # a reserve: released by its own program
    ],
)
def test_a_folder_outside(given: Any, stage: str) -> None:
    assert lifecycle.from_outside(given).stage == stage
    # Its project in Studio says the same: a published reel never waits for an approval.
    assert project(content=given).stage == stage


def test_a_post_that_a_scan_saw_counts() -> None:
    post = {"platform": "youtube", "status": "published", "published_at": NOW.isoformat(),
            "url": "https://y", "post_id": "1"}  # fmt: skip
    seen = item(None, posts=[post])
    assert project(content=seen).stage == "published"
    one = item("scheduled", ("youtube", "confirming"), posts=[post])
    (place,) = lifecycle.from_outside(one).destinations
    assert (place["state"], place["url"]) == ("published", "https://y")


def test_studio_itself() -> None:
    assert project().stage == "waiting"
    assert project(finished=False).stage == "draft"
    assert project(finished=False, busy=("render",)).stage == "rendering"
    assert project(busy=("qa",)).stage == "checking"
    assert project(approved=True).stage == "approved"
    assert project(state="archived").stage == "archived"
    assert project(approved=True, posts=(("instagram", "scheduled"),)).stage == "scheduled"
    both = project(approved=True, posts=(("instagram", "published"), ("youtube", "failed")))
    assert both.stage == "partly_published" and len(both.destinations) == 2
    assert project(posts=(("instagram", "cancelled"),)).stage == "waiting"
    assert project(posts=(("instagram", "needs_review"),)).stage == "unconfirmed"


def test_changes_asked_for_hold_for_that_version_only() -> None:
    asked = {"revision": 3, "note": "Shorter"}
    e = project(review=asked)
    assert (e.stage, e.note) == ("changes_requested", "Shorter")
    assert project(review={**asked, "revision": 2}).stage == "waiting"
    # A reserve outside goes back too; a plan of another program goes on, with the note shown.
    assert project(review=asked, content=item("completed")).stage == "changes_requested"
    e = project(review=asked, content=item("scheduled", ("instagram", "waiting")))
    assert (e.stage, e.note) == ("scheduled", "Shorter")


def test_what_was_edited_after_its_program_finished_it() -> None:
    e = project(edited=True, content=item("scheduled", ("instagram", "waiting")))
    assert (e.stage, e.changed, e.managed) == ("scheduled", "edited", "outside")
    # A reserve that was changed here needs a decision here.
    assert project(edited=True, content=item("completed")).stage == "waiting"
    assert project(content=item("completed", synced={"waiting": "v2"})).changed == "newer_video"


def test_a_failed_post_of_an_earlier_version_does_not_hide_the_new_one() -> None:
    e = project(posts=(("instagram", "failed"),))
    assert e.stage == "waiting" and e.destinations[0]["state"] == "failed"
    assert project(approved=True, posts=(("instagram", "failed"),)).stage == "approved"
    # Online on another platform: that stays the news.
    both = project(posts=(("instagram", "failed"), ("youtube", "published")))
    assert both.stage == "partly_published"


def test_studios_own_posts_go_before_the_folders_stage() -> None:
    for own, stage in (("scheduled", "scheduled"), ("published", "published")):
        for theirs in ("replaced", "retry"):
            e = project(approved=True, posts=(("instagram", own),), content=item(theirs))
            assert e.stage == stage
    assert project(edited=True, content=item("replaced")).stage == "waiting"
    assert project(content=item("replaced")).stage == "archived"


def test_an_edit_needs_a_decision_also_when_the_folder_has_a_newer_video() -> None:
    e = project(edited=True, content=item("completed", synced={"waiting": "v2"}))
    assert (e.stage, e.changed) == ("waiting", "newer_video")


def test_other_words_than_the_folder_gave_are_an_edit() -> None:
    left = {"video": "v", "cover": "c", "title": "P", "caption": "Old"}
    plan = item("scheduled", ("instagram", "waiting"), synced={"left": left})
    assert project(content=plan, caption="Old").changed is None
    e = project(content=plan, caption="New")
    assert (e.stage, e.changed) == ("scheduled", "edited")
    assert project(content=plan, caption="Old", cover="other").changed == "edited"


def test_an_unknown_outcome_is_never_released_again() -> None:
    sent = {"platform": "instagram", "status": "unconfirmed", "published_at": None, "url": None,
            "post_id": "1"}  # fmt: skip
    assert lifecycle.from_outside(item("completed", posts=[sent])).stage == "unconfirmed"


def test_one_platform_by_two_ways_is_one_place() -> None:
    theirs = item("scheduled", ("instagram", "published"), ("youtube", "failed"))
    e = project(approved=True, posts=(("youtube", "published"),), content=theirs)
    assert e.stage == "published" and len(e.destinations) == 2


def test_after_a_hand_over_the_folders_plans_are_void() -> None:
    old = item("scheduled", ("instagram", "published"), ("youtube", "scheduled"))
    e = lifecycle.from_outside(old, followed=False)
    assert e.stage == "published" and len(e.destinations) == 1


def test_a_video_changed_after_it_was_posted_says_so() -> None:
    e = project(posts=(("instagram", "published"),), sent_revision=2)
    assert (e.stage, e.changed) == ("published", "edited")
    assert project(posts=(("instagram", "published"),), sent_revision=3).changed is None


def test_the_time_that_matters() -> None:
    later = NOW + timedelta(hours=2)
    places = [
        {"state": "published", "at": NOW, "published_at": NOW},
        {"state": "scheduled", "at": later, "published_at": None},
    ]
    assert lifecycle.when("partly_published", places) == later
    assert lifecycle.when("published", places[:1]) == NOW
