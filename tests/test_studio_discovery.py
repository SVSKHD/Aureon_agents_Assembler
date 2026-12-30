"""Scanning production folders without a database (app/studio/discovery.py)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.studio import discovery as d
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings

SLOT = "2026-12-28-1400"


def write(path: Path, content: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())


def campaign(root: Path) -> None:
    """The layout of a real campaign folder, with made-up numbers."""
    write(
        root / "plan.json", {"slots": {SLOT: {"topic": "Squat", "kind": "technique", "arm": "cue"}}}
    )
    reel = root / "reels" / SLOT
    write(reel / "manifest.json", {
        "title": "Squat depth", "master": "final.mp4", "sha256": "a" * 64, "duration_seconds": 30.0,
        "instagram": {"caption": "Go deeper"}, "youtube": {"title": "Squat"},
    })  # fmt: skip
    for name in ("final.mp4", "preview.mp4", "cover.jpg", "audio/raw/full.mp3", "script/script.md",
                 "audio/stems/drums.wav", "plates/1.png", ".env", "metadata/token.json",
                 "old/final.mp4", "frame.py"):  # fmt: skip
        write(reel / name, b"data of " + name.encode())
    write(root / "state" / f"{SLOT}.json", {
        "instagram": {"state": "verified", "id": "181", "url": "https://www.instagram.com/reel/x/",
                      "published_at": "2026-12-28T08:30:08+0000", "container": "9"},
        "youtube": {"state": "uploaded", "id": "qw_-b", "url": "javascript:alert(1)",
                    "scheduled": "2026-12-28T08:30:00Z"},
    })  # fmt: skip
    write(root / "analytics" / f"{SLOT}-24h.json", {
        "taken": {"instagram": "2026-12-29T14:00:00+05:30", "youtube": "2026-12-29 14:00"},
        "instagram": {"views": 144, "saved": 1, "reach": "unavailable: HTTP 400", "like_count": 2,
                      "reels_skip_rate": 63.3},
        "youtube": {"public": {"viewCount": "110"}, "private": []},
    })  # fmt: skip


def scan(root: Path, brand: str = "motiondozze") -> d.Scan:
    return d.Walker(brand, "campaign", root, lambda: None).run()


def test_a_campaign_folder_becomes_an_item_with_its_posts_and_numbers(tmp_path: Path) -> None:
    campaign(tmp_path)
    (i,) = scan(tmp_path).items
    assert (i.key, i.title, i.caption, i.seconds) == (
        f"campaign:reels/{SLOT}", "Squat depth", "Go deeper", 30.0,
    )  # fmt: skip
    assert i.labels == {"topic": "Squat", "format": "technique", "hook": "cue"}
    roles = {f["path"].removeprefix(f"reels/{SLOT}/"): f["role"] for f in i.files}
    assert roles == {
        "manifest.json": "source", "final.mp4": "video", "preview.mp4": "other_video",
        "cover.jpg": "cover", "audio/raw/full.mp3": "narration", "script/script.md": "script",
        "frame.py": "source",
    }  # fmt: skip
    ig, yt = i.posts
    assert ig == {
        "platform": "instagram", "post_id": "181", "url": "https://www.instagram.com/reel/x/",
        "published_at": "2026-12-28T08:30:08+00:00", "status": "published",
    }  # fmt: skip
    # Uploaded is not published, and only an https address is kept.
    assert (yt["status"], yt["published_at"], yt["url"]) == ("unconfirmed", None, None)
    # A text instead of a number is unknown; a time without a zone is not used.
    assert i.readings == [
        {"platform": "instagram", "observed_at": "2026-12-29T08:30:00+00:00",
         "metrics": {"views": 144, "saves": 1, "ig_skip_rate": 63.3}}
    ]  # fmt: skip


def test_a_plan_without_a_folder_is_an_item_too(tmp_path: Path) -> None:
    campaign(tmp_path)
    plan = {"slots": {SLOT: {"topic": "Squat"}, "2026-12-29-0600": {"topic": "Rows"}}}
    write(tmp_path / "plan.json", plan)
    write(tmp_path / "state/production.json", {"reels": {SLOT: "published", "backup-1": "planned"}})
    write(tmp_path / "images/2027-01-01-0000/image.jpg", b"x")
    write(tmp_path / "images/2027-01-01-0000/caption.txt", b"Happy New Year")
    items = {i.key: i for i in scan(tmp_path).items}
    assert list(items) == [
        f"campaign:reels/{SLOT}", "campaign:reels/2026-12-29-0600", "campaign:reels/backup-1",
        "campaign:images/2027-01-01-0000",
    ]  # fmt: skip
    brief, picture = items["campaign:reels/2026-12-29-0600"], items[list(items)[3]]
    assert (brief.title, brief.files, brief.plan and brief.plan.stage) == ("Rows", [], None)
    assert picture.caption == "Happy New Year" and picture.files[1]["role"] == "image"


def test_youtube_rows_have_studios_names() -> None:
    doc = {
        "taken": {"youtube": "2026-12-29T14:00:00+05:30"},
        "youtube": {"public": {"viewCount": "7", "likeCount": "x"},
                    "private": [[5, 12.5, 41.0, 1, 0]]},
    }  # fmt: skip
    (r,) = d.readings_of(doc)
    assert r["metrics"] == {
        "views": 7, "average_view_seconds": 12.5, "average_view_percent": 41.0, "shares": 1,
        "followers_gained": 0,
    }  # fmt: skip
    assert d.readings_of({"taken": 1, "youtube": [], "instagram": "x"}) == []


def test_plain_folders_and_exports(tmp_path: Path) -> None:
    for name in ("one.mp4", "one_cover.jpg", "two.mp4"):
        write(tmp_path / "exports" / name, b"x")
    write(tmp_path / "reel-002" / "Reel002.mp4", b"x")
    write(tmp_path / "reel-002" / "caption.txt", b"Hello")
    write(tmp_path / "reel-002" / "source.tar", b"x")
    (alone,) = scan(tmp_path / "reel-002").items
    assert (alone.key, alone.title) == ("campaign:Reel002.mp4", "Reel002")
    items = {i.key: i for i in scan(tmp_path).items}
    assert set(items) == {
        "campaign:exports/one.mp4", "campaign:exports/two.mp4", "campaign:reel-002"
    }  # fmt: skip
    assert [f["role"] for f in items["campaign:exports/one.mp4"].files] == ["video", "cover"]
    assert items["campaign:reel-002"].caption == "Hello" and items["campaign:reel-002"].posts == []


def test_links_other_brands_and_aquakart_are_left_alone(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    write(outside / "v.mp4", b"x")
    root = tmp_path / "root"
    write(root / "ok" / "v.mp4", b"x")
    write(root / "Aquakart-reel" / "v.mp4", b"x")
    write(root / "foreign" / "project.json", {"brandId": "svskhd"})
    write(root / "foreign" / "v.mp4", b"x")
    (root / "link").symlink_to(outside)
    (root / "ok" / "cover.jpg").symlink_to(outside / "v.mp4")
    os.mkfifo(root / "ok" / "pipe.mp4")
    s = scan(root)
    assert [i.key for i in s.items] == ["campaign:ok"] and s.other_brands == 1
    assert [f["path"] for f in s.items[0].files] == ["ok/v.mp4"]
    (tmp_path / "alias").symlink_to(root)
    for gone in ("alias", "nothing"):
        with pytest.raises(StudioError, match="is not there"):
            scan(tmp_path / gone)


def test_a_scan_that_did_not_see_everything_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(4):
        write(tmp_path / f"r{n}" / "v.mp4", b"x")
    monkeypatch.setattr(d, "MAX_ITEMS", 2)
    s = scan(tmp_path)
    assert len(s.items) == 2 and s.truncated


def test_only_new_or_changed_files_are_read(tmp_path: Path) -> None:
    write(tmp_path / "a" / "v.mp4", b"video")
    write(tmp_path / "a" / "cover.jpg", b"cover")
    run: Any = SimpleNamespace(check=lambda: None, progress=0)
    first = scan(tmp_path).items
    assert d._fill(tmp_path, first, {}, run) == 10
    old = {i.key: {f["path"]: f for f in i.files} for i in first}
    second = scan(tmp_path).items
    assert d._fill(tmp_path, second, old, run) == 0 and second[0].files == first[0].files
    write(tmp_path / "a" / "v.mp4", b"another")
    third = scan(tmp_path).items
    assert d._fill(tmp_path, third, old, run) == 7
    assert third[0].files[1]["sha256"] != first[0].files[1]["sha256"]


def test_what_was_known_survives_the_files(tmp_path: Path) -> None:
    campaign(tmp_path)
    run: Any = SimpleNamespace(check=lambda: None, progress=0)
    (i,) = scan(tmp_path).items
    d._fill(tmp_path, [i], {}, run)
    before = d.merge(i, None)
    sha = before["video_sha256"]
    assert sha == next(f["sha256"] for f in i.files if f["role"] == "video") != "a" * 64
    # The campaign deletes the video after posting, and a later file has fewer facts.
    (tmp_path / "reels" / SLOT / "final.mp4").unlink()
    (tmp_path / "analytics" / f"{SLOT}-24h.json").unlink()
    write(tmp_path / "state" / f"{SLOT}.json", {"instagram": {"id": "181"}})
    (later,) = scan(tmp_path).items
    after = d.merge(later, SimpleNamespace(**before))  # type: ignore[arg-type]
    gone = next(f for f in after["files"] if f["path"].endswith("final.mp4"))
    assert not gone["available"] and gone["sha256"] == sha == after["video_sha256"]
    assert after["posts"] == before["posts"] and after["readings"] == before["readings"]
    # Never seen: the folder's own word is all there is.
    assert d.merge(later, None)["video_sha256"] == "a" * 64


@pytest.mark.parametrize(
    "roots",
    [{"motiondozze": {"x": "relative"}}, {"motiondozze": {"x": "/a/../b"}},
     {"motiondozze": {"X y": "/a"}}, {"motiondozze": {"x": "/srv/AquaKart-reels"}},
     {"aquakart": {"x": "/a"}}],
)  # fmt: skip
def test_unsafe_folders_are_refused_in_the_settings(roots: Any) -> None:
    with pytest.raises(ValueError, match=r"folder|Aquakart"):
        StudioSettings(STUDIO_CONTENT_ROOTS=roots)
