"""Where every video of a brand stands, from the first draft to the last platform.

Two programs can be in charge of a video: Studio itself, and a production folder outside it that
plans, renders and posts on its own (app/studio/campaign.py). This module reads what both wrote
down and answers in one set of words. It decides nothing and changes nothing.

Each platform keeps its own state. The stage of the video follows from them:

    draft, rendering, checking          it is being made
    waiting, changes_requested          a finished video that a person has to decide about
    approved                            released, not planned yet
    scheduled, publishing               on its way
    published, partly_published         online everywhere, or only on some of its platforms
    failed                              nothing was posted, or a platform refused it
    unconfirmed                         sent, but nobody saw it online: look before trying again
    archived                            put away
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import anyio
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only

from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioContentItem,
    StudioJob,
    StudioProject,
    StudioPublication,
    StudioRevision,
)
from app.studio import jobs, projects
from app.studio.calendar import file_path
from app.studio.errors import StudioError
from app.studio.files import StudioFiles

STAGES = (
    "draft", "rendering", "checking", "waiting", "changes_requested", "approved", "scheduled",
    "publishing", "published", "partly_published", "failed", "unconfirmed", "archived",
)  # fmt: skip
# One platform's state, in the words of both programs.
_OWN = {
    "scheduled": "scheduled", "processing": "publishing", "publishing": "publishing",
    "published": "published", "needs_review": "unconfirmed", "failed": "failed",
    "missed": "failed",
}  # fmt: skip
_OUTSIDE = {
    "waiting": "scheduled", "scheduled": "scheduled", "uploaded": "scheduled",
    "sending": "publishing", "confirming": "publishing", "published": "published",
    "unverified": "unconfirmed", "failed": "failed", "missed": "failed",
}  # fmt: skip
# The folder's own work, before there is a finished video.
_MAKING = {
    "planned": "draft", "approved": "draft", "queued": "rendering", "rendering": "rendering",
    "retry": "rendering",
}  # fmt: skip
MAX = 1000


@dataclass(slots=True)
class Entry:
    title: str
    stage: str
    managed: str
    project_id: str | None = None
    content_id: uuid.UUID | None = None
    revision: int | None = None
    approved_revision: int | None = None
    at: datetime | None = None
    updated_at: datetime | None = None
    production: str | None = None
    # edited: changed in Studio since. newer_video: the folder made another one meanwhile.
    changed: str | None = None
    note: str | None = None
    destinations: list[dict[str, Any]] = field(default_factory=list)
    video_asset_id: str | None = None
    cover_asset_id: str | None = None
    video_path: str | None = None
    cover_path: str | None = None


def together(states: Iterable[str]) -> str | None:
    """The stage of a video from the states of its platforms. None: it goes nowhere yet."""
    s = set(states)
    if not s:
        return None
    if s == {"published"}:
        return "published"
    if "published" in s:
        return "partly_published"
    # What needs a person goes before what runs by itself.
    return next(x for x in ("unconfirmed", "failed", "publishing", "scheduled") if x in s)


def _time(v: Any) -> datetime | None:
    return datetime.fromisoformat(v) if isinstance(v, str) else None


def outside(item: StudioContentItem, *, followed: bool = True) -> list[dict[str, Any]]:
    """The platforms of a folder's video, as its own publisher wrote it down. `followed`: the
    folder is still read. After a hand-over its plans are void; what went out stays."""
    out = {
        p["platform"]: {
            "platform": p["platform"], "account_id": None, "state": _OUTSIDE[p["state"]],
            "at": _time(p["at"]) or item.scheduled_at, "published_at": _time(p["published_at"]),
            "url": p["url"], "note": p["note"],
        }
        for p in item.schedule
    }  # fmt: skip
    # What a scan saw goes before the publisher's record; what it only sent fills a gap in it.
    for p in item.posts:
        seen, had = p["status"] == "published", out.get(p["platform"])
        if had is None or (seen and had["state"] != "published"):
            when = _time(p["published_at"])
            out[p["platform"]] = {
                "platform": p["platform"], "account_id": None,
                "state": "published" if seen else "unconfirmed", "at": when,
                "published_at": when if seen else None, "url": p["url"], "note": None,
            }  # fmt: skip
    if not followed:
        gone = ("published", "unconfirmed")
        out = {k: d for k, d in out.items() if d["state"] in gone}
    return sorted(out.values(), key=lambda d: d["platform"])


def own(posts: Iterable[StudioPublication]) -> list[dict[str, Any]]:
    return [
        {"platform": q.platform, "account_id": q.account_id, "state": _OWN[q.status],
         "at": q.publish_at, "published_at": q.published_at, "url": q.permalink, "note": q.error}
        for q in sorted(posts, key=lambda q: (q.platform, str(q.account_id)))
        if q.status != "cancelled"
    ]  # fmt: skip


def when(stage: str, places: Sequence[Mapping[str, Any]]) -> datetime | None:
    """The time that matters now: the next post, or for a finished one the last."""
    left: list[datetime] = [d["at"] for d in places if d["state"] != "published" and d["at"]]
    seen: list[datetime] = [
        x for d in places if d["state"] == "published" and (x := d["published_at"] or d["at"])
    ]
    if stage == "published" and seen:
        return max(seen)
    return min(left) if left else max(seen) if seen else None


def order(e: Entry) -> tuple[bool, datetime, str]:
    """By the time that matters; what has none comes last."""
    at = e.at or e.updated_at
    return (e.at is None, at or datetime.max.replace(tzinfo=UTC), e.title)


def merged(
    mine: list[dict[str, Any]], theirs: list[dict[str, Any]], old: set[int]
) -> tuple[list[dict[str, Any]], str | None]:
    """All places, and the stage they give. `old`: which of `mine` failed for an earlier version.

    A platform that has the video by one way is not failed or waiting by the other, and a post
    that failed for an earlier version says nothing about this one."""
    here = {d["platform"] for d in mine if d["state"] != "failed"}
    online = {d["platform"] for d in mine if d["state"] == "published"}
    theirs = [
        d for d in theirs
        if d["state"] == "published"
        or d["platform"] not in (here if d["state"] == "failed" else online)
    ]  # fmt: skip
    seen = {d["platform"] for d in theirs if d["state"] == "published"}
    out = bool(online or seen)
    count = [
        d["state"] for n, d in enumerate(mine)
        if d["state"] != "failed" or not (d["platform"] in seen or (n in old and not out))
    ]  # fmt: skip
    return mine + theirs, together(count + [d["state"] for d in theirs])


def from_outside(item: StudioContentItem, *, followed: bool = True) -> Entry:
    places = outside(item, followed=followed)
    stage = together(d["state"] for d in places)
    if item.stage == "replaced":
        stage = "archived"
    elif stage in (None, "scheduled") and item.stage in _MAKING:
        stage = _MAKING[item.stage]
    elif stage is None:
        # Finished and without a time, such as a reserve: its folder released it.
        stage = {"published": "published"}.get(item.stage or "", "approved")
    return Entry(
        title=item.title, stage=stage, managed="outside", content_id=item.id, at=when(stage, places)
        or item.scheduled_at, updated_at=item.last_seen_at, production=item.stage,
        destinations=places, video_path=file_path(item, "video"),
        cover_path=file_path(item, "cover") or file_path(item, "image"),
    )  # fmt: skip


def _edited(item: StudioContentItem, r: StudioRevision, cover: str | None) -> bool:
    """Is this another video, cover or text than the project last had from its folder?"""
    left = item.synced.get("left") or {}
    return bool(
        r.render_required
        or ("title" in left and left["title"] and left["title"] != r.title)
        or ("caption" in left and left["caption"] and left["caption"] != r.caption)
        or (cover and left.get("cover") and left["cover"] != cover)
    )


def from_project(
    p: StudioProject, r: StudioRevision, *, finished: bool, busy: set[str],
    approval: StudioApproval | None, posts: Iterable[StudioPublication],
    item: StudioContentItem | None, followed: bool = True, cover: str | None = None,
    versions: Mapping[uuid.UUID, int] | None = None,
) -> Entry:  # fmt: skip
    """`finished`: there is a video of exactly this revision. `busy`: kinds of open jobs. `cover`:
    the checksum of the cover. `versions`: the revision that each approval was given for."""
    known = item is not None and bool(item.stage or item.schedule or item.posts)
    e = from_outside(item, followed=followed) if item is not None and known else None
    theirs, their_stage = (e.destinations, e.stage) if e else ([], None)
    sent = sorted(
        (q for q in posts if q.status != "cancelled"), key=lambda q: (q.platform, str(q.account_id))
    )
    old = {n for n, q in enumerate(sent) if approval is None or q.approval_id != approval.id}
    places, stage = merged(own(sent), theirs, old)
    e = e or Entry(title=r.title, stage="draft", managed="studio")
    e.title, e.project_id, e.revision = r.title, p.id, p.current_revision
    e.video_asset_id, e.cover_asset_id = r.video_asset_id, r.cover_asset_id
    e.updated_at = p.updated_at
    e.destinations, e.approved_revision = places, approval.revision if approval else None
    went = {(versions or {}).get(q.approval_id) for q in sent if q.status == "published"} - {None}
    edited = bool(went) and p.current_revision not in went
    if item is not None:
        e.content_id = item.id
        edited = edited or (known and not went and _edited(item, r, cover))
    if item is not None and item.synced.get("waiting"):
        e.changed = "newer_video"
    elif edited:
        e.changed = "edited"
    asked = p.review if p.review and p.review.get("revision") == p.current_revision else None
    if asked and approval is None:  # also told where another program goes on with its plan
        e.note = asked.get("note") or None
    # What was changed, sent back or approved here needs its decision here, unless the other
    # program has a post of it that waits or is out.
    touched = bool(asked or edited or approval)
    if p.state == "archived":
        e.stage = "archived"
    elif sent and stage:
        e.stage = stage
    elif their_stage and not (touched and their_stage in ("approved", "archived", "failed")):
        e.stage = their_stage
    elif busy & {"render", "part"}:
        e.stage = "rendering"
    elif approval is not None:
        e.stage = "approved"
    elif asked:
        e.stage = "changes_requested"
    elif finished:
        e.stage = "checking" if "qa" in busy else "waiting"
    else:
        e.stage = "draft"
    e.at = when(e.stage, places) or e.at
    return e


def _rank(item: StudioContentItem) -> tuple[bool, bool]:
    return (any(d["state"] == "published" for d in outside(item)), bool(item.schedule))


async def entries(
    db: AsyncSession, files: StudioFiles, brand: str, sources: Iterable[str],
    *, archived: bool = False,
) -> list[Entry]:  # fmt: skip
    """Every video of the brand: its projects, and what the folders outside plan or posted."""
    p, r, i, a = StudioProject, StudioRevision, StudioContentItem, StudioAsset
    query = (
        select(p, r)
        .join(r, and_(r.brand_id == p.brand_id, r.project_id == p.id,
                      r.number == p.current_revision))
        .options(*projects.no_documents())
        .where(p.brand_id == brand)
        .order_by(p.updated_at.desc(), p.id)
        .limit(MAX)
    )  # fmt: skip
    if not archived:
        query = query.where(p.state == "active")
    rows = list((await db.execute(query)).tuples())
    ids = [x.id for x, _ in rows]
    active: dict[str, StudioApproval] = {}
    versions: dict[uuid.UUID, int] = {}
    c = StudioApproval
    for given in await db.scalars(
        select(c)
        .options(load_only(c.id, c.project_id, c.revision, c.status, raiseload=True))
        .where(c.brand_id == brand, c.project_id.in_(ids))
    ):
        versions[given.id] = given.revision
        if given.status == "active":
            active[given.project_id] = given
    posts: dict[str, list[StudioPublication]] = defaultdict(list)
    for q in await db.scalars(
        select(StudioPublication).where(
            StudioPublication.brand_id == brand, StudioPublication.project_id.in_(ids)
        )
    ):
        posts[q.project_id].append(q)
    busy: dict[str, set[str]] = defaultdict(set)
    for pid, kind in await db.execute(
        select(StudioJob.project_id, StudioJob.kind).where(
            StudioJob.brand_id == brand, StudioJob.project_id.in_(ids),
            StudioJob.status.in_(jobs.OPEN), StudioJob.kind.in_(("render", "part", "qa")),
        )
    ):  # fmt: skip
        busy[str(pid)].add(kind)
    covers = {(y.project_id, y.cover_asset_id) for _, y in rows if y.cover_asset_id}
    made = list(
        await db.scalars(
            select(a)
            .where(
                a.brand_id == brand, a.project_id.in_(ids), a.purged_at.is_(None),
                or_(a.role.in_(("export", "original_video")),
                    a.id.in_({k for _, k in covers})),
            )
            .order_by(a.created_at, a.id)
        )
    )  # fmt: skip
    sha = {(x.project_id, x.id): x.sha256 for x in made}
    looks = {(x.id, y.visual_hash) for x, y in rows if y.render_required}
    drawn = [x for x in made if x.role == "export" and (x.project_id, x.visual_hash) in looks]
    # A row can outlive its file. Asked only for the few that decide something.
    there = await anyio.to_thread.run_sync(
        lambda: {(x.project_id, x.visual_hash) for x in drawn if files.present(x)}
    )
    known = tuple(f"{s}:" for s in sources)
    items = list(
        await db.scalars(
            select(i)
            .options(defer(i.caption), defer(i.readings), defer(i.details))
            .where(
                i.brand_id == brand,
                or_(i.project_id.is_not(None), i.stage.is_not(None), i.scheduled_at.is_not(None),
                    i.posts != []),
            )
            .order_by(
                func.coalesce(i.project_id.in_(ids), False).desc(),
                i.scheduled_at.desc().nulls_last(), i.id,
            )
            .limit(2 * MAX)
        )
    )  # fmt: skip
    # After a hand-over the folder is not read any more; only what went out still counts.
    read = {x.id for x in items if x.source_key.startswith(known)}
    items = [x for x in items if x.id in read or outside(x, followed=False)]
    follows = {x.project_id: x for x in items if x.project_id is not None}
    # The same video, unchanged, in a project that does not follow the folder: an earlier import.
    same: dict[str, StudioContentItem] = {}
    for x in items:
        had = same.get(x.video_sha256 or "")
        if x.video_sha256 and (had is None or _rank(x) > _rank(had)):
            same[x.video_sha256] = x
    out: list[Entry] = []
    told: set[uuid.UUID] = set()
    for proj, rev in rows:
        mine = follows.get(proj.id)
        if mine is None and not rev.render_required:
            mine = same.get(sha.get((proj.id, rev.video_asset_id or ""), ""))
        if mine is not None:
            told.add(mine.id)
        whole = rev.video_asset_id is not None
        if rev.render_required:
            whole = (proj.id, rev.visual_hash) in there
        e = from_project(
            proj, rev, finished=whole, busy=busy[proj.id], approval=active.get(proj.id),
            posts=posts[proj.id], item=mine, followed=mine is not None and mine.id in read,
            cover=sha.get((proj.id, rev.cover_asset_id or "")), versions=versions,
        )  # fmt: skip
        if archived or e.stage != "archived":
            out.append(e)
    for item in items:
        # A project that is not among the rows is archived, and was not asked for.
        if item.id in told or item.project_id is not None:
            continue
        e = from_outside(item, followed=item.id in read)
        if archived or e.stage != "archived":
            out.append(e)
    return out


async def request_changes(
    db: AsyncSession, brand: str, project_id: str, revision: int, note: str, actor: uuid.UUID,
    at: datetime,
) -> StudioProject:  # fmt: skip
    """A person sends a version back. Saving another version answers it. What is approved has to
    be withdrawn first: that also takes back the posts that wait."""
    p = await projects.get_project(db, brand, project_id, lock=True, active=True)
    if p.current_revision != revision:
        raise StudioError(409, "revision_conflict", "The project changed meanwhile; reload it.")
    if await db.scalar(
        select(StudioApproval.id).where(
            StudioApproval.brand_id == brand, StudioApproval.project_id == project_id,
            StudioApproval.status == "active",
        )
    ):  # fmt: skip
        raise StudioError(409, "approved", "This version is approved. Withdraw the approval first.")
    p.review = {"revision": revision, "note": note, "by": str(actor), "at": at.isoformat()}
    await db.flush()
    return p
