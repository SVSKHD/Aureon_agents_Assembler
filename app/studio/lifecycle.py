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
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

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


def outside(item: StudioContentItem) -> list[dict[str, Any]]:
    """The platforms of a folder's video, as its own publisher wrote it down."""
    out = {
        p["platform"]: {
            "platform": p["platform"], "account_id": None, "state": _OUTSIDE[p["state"]],
            "at": _time(p["at"]) or item.scheduled_at, "published_at": _time(p["published_at"]),
            "url": p["url"], "note": p["note"],
        }
        for p in item.schedule
    }  # fmt: skip
    # Seen online by a scan, whatever the publisher's record says.
    for p in item.posts:
        if p["status"] == "published" and out.get(p["platform"], {}).get("state") != "published":
            when = _time(p["published_at"])
            out[p["platform"]] = {
                "platform": p["platform"], "account_id": None, "state": "published", "at": when,
                "published_at": when, "url": p["url"], "note": None,
            }  # fmt: skip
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


def from_outside(item: StudioContentItem) -> Entry:
    places = outside(item)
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


def from_project(
    p: StudioProject, r: StudioRevision, *, finished: bool, busy: set[str],
    approval: StudioApproval | None, posts: Iterable[StudioPublication],
    item: StudioContentItem | None,
) -> Entry:  # fmt: skip
    """`finished`: there is a video of exactly this revision. `busy`: kinds of open jobs."""
    e = (
        from_outside(item)
        if item is not None and (item.stage or item.schedule or item.posts)
        else None
    )
    places = own(posts) + (e.destinations if e else [])
    e = e or Entry(title=r.title, stage="draft", managed="studio")
    e.title, e.project_id, e.revision = r.title, p.id, p.current_revision
    e.video_asset_id, e.cover_asset_id = r.video_asset_id, r.cover_asset_id
    e.updated_at = p.updated_at
    e.destinations, e.approved_revision = places, approval.revision if approval else None
    if item is not None:
        e.content_id = item.id
        if item.synced.get("waiting"):
            e.changed = "newer_video"
        elif e.managed == "outside" and r.render_required:
            e.changed = "edited"
    asked = p.review if p.review and p.review.get("revision") == p.current_revision else None
    if asked and approval is None:  # also told where another program goes on with its plan
        e.note = asked.get("note") or None
    if p.state == "archived":
        e.stage = "archived"
    elif on := together(d["state"] for d in places):
        if not (e.managed == "outside" and e.stage in ("draft", "rendering", "archived")):
            e.stage = on
    elif e.managed == "outside" and (e.stage != "approved" or not (asked or e.changed == "edited")):
        pass  # its own program released it; only what was changed here needs a decision here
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
        .where(p.brand_id == brand)
        .order_by(p.updated_at.desc())
        .limit(MAX)
    )  # fmt: skip
    if not archived:
        query = query.where(p.state == "active")
    rows = list((await db.execute(query)).tuples())
    ids = [x.id for x, _ in rows]
    active = {
        x.project_id: x
        for x in await db.scalars(
            select(StudioApproval).where(
                StudioApproval.brand_id == brand, StudioApproval.status == "active",
                StudioApproval.project_id.in_(ids),
            )
        )
    }  # fmt: skip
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
    made = list(
        await db.scalars(
            select(a).where(
                a.brand_id == brand, a.project_id.in_(ids), a.purged_at.is_(None),
                a.role.in_(("export", "original_video")),
            )
        )
    )  # fmt: skip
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
            .where(
                i.brand_id == brand,
                or_(i.project_id.is_not(None), i.stage.is_not(None), i.scheduled_at.is_not(None),
                    i.posts != []),
            )
            .order_by(i.scheduled_at.desc().nulls_last())
            .limit(MAX)
        )
    )  # fmt: skip
    # After a hand-over the folder is not read any more; only what was posted still counts.
    items = [
        x for x in items
        if x.source_key.startswith(known)
        or any(d["state"] == "published" for d in outside(x))
    ]  # fmt: skip
    follows = {x.project_id: x for x in items if x.project_id is not None}
    same = {x.video_sha256: x for x in items if x.video_sha256 and x.project_id is None}
    for m in made:  # an older import of the same video, made before projects followed a folder
        if m.project_id not in follows and (x := same.pop(m.sha256, None)) is not None:
            follows[m.project_id] = x
    out: list[Entry] = []
    told: set[uuid.UUID] = set()
    for proj, rev in rows:
        mine = follows.get(proj.id)
        if mine is not None:
            told.add(mine.id)
        whole = rev.video_asset_id is not None
        if rev.render_required:
            whole = (proj.id, rev.visual_hash) in there
        out.append(
            from_project(
                proj, rev, finished=whole, busy=busy[proj.id], approval=active.get(proj.id),
                posts=posts[proj.id], item=mine,
            )
        )  # fmt: skip
    for item in items:
        # A project that is not among the rows is archived, and was not asked for.
        if item.id in told or item.project_id is not None:
            continue
        e = from_outside(item)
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
