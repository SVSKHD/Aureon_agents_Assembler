"""What a project is needed for, and putting one away (docs/54-studio.md).

An archived project is read-only and out of the way. Nothing of it is deleted: its revisions,
approvals, posts and files stay, and it can be restored at any time. Studio has no way to delete a
project. A project that something still counts on cannot be archived, and retention leaves its
files alone.
"""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioContentItem,
    StudioJob,
    StudioProject,
    StudioPublication,
)
from app.studio import jobs, projects
from app.studio.errors import StudioError
from app.studio.settings import studio_settings

# failed and missed: nothing was posted and nothing will be, unless a person asks again.
WAITING = ("scheduled", "processing", "publishing", "needs_review")
WORDS = {
    "approved": "it is approved and not posted yet",
    "posts_open": "a post of it is waiting or unclear",
    "campaign": "a running campaign uses its video",
    "work_running": "work on it is waiting or running",
}


async def promised(db: AsyncSession, brand: str, pid: str) -> list[str]:
    """approved, posts_open: what people or platforms were promised of this project."""
    q, a, out = StudioPublication, StudioApproval, []
    active = await db.scalar(
        select(a.artifact).where(
            a.brand_id == brand, a.project_id == pid, a.status == "active"
        ).limit(1)
    )  # fmt: skip
    if active is not None:
        # One account's post does not end what was approved for the others. An account gets one
        # post of a project, so one from an earlier approval counts too.
        posted = await db.scalars(
            select(q.account_id).where(
                q.brand_id == brand, q.project_id == pid, q.status == "published"
            )
        )
        if {str(d["accountId"]) for d in active["destinations"]} - {str(x) for x in posted}:
            out.append("approved")
    if await db.scalar(
        select(q.id)
        .where(q.brand_id == brand, q.project_id == pid, q.status.in_(WAITING))
        .limit(1)
    ):  # fmt: skip
        out.append("posts_open")
    return out


async def in_campaign(db: AsyncSession, brand: str, pid: str) -> bool:
    """A production folder outside Studio still plans, makes or posts this project's video. A
    folder that Studio does not look at any more says nothing."""
    i, a = StudioContentItem, StudioAsset
    roots = studio_settings().STUDIO_CONTENT_ROOTS.get(brand, {})
    if not roots:
        return False
    videos = select(a.sha256).where(
        a.brand_id == brand, a.project_id == pid, a.role.in_(("original_video", "export"))
    )
    return bool(
        await db.scalar(
            select(i.id)
            .where(
                i.brand_id == brand, or_(i.project_id == pid, i.video_sha256.in_(videos)),
                or_(*(i.source_key.startswith(f"{r}:", autoescape=True) for r in roots)),
                i.stage.is_not(None), i.stage.not_in(("published", "replaced")),
            )
            .limit(1)
        )
    )  # fmt: skip


async def reasons(db: AsyncSession, brand: str, pid: str) -> list[str]:
    """Why this project cannot be archived. Empty: nothing needs it."""
    out = await promised(db, brand, pid)
    if await in_campaign(db, brand, pid):
        out.append("campaign")
    j = StudioJob
    if await db.scalar(
        select(j.id)
        .where(j.brand_id == brand, j.project_id == pid, j.status.in_(jobs.OPEN))
        .limit(1)
    ):  # fmt: skip
        out.append("work_running")
    return out


async def archive(db: AsyncSession, brand: str, pid: str) -> tuple[StudioProject, bool]:
    """(project, changed). The project's lock is held: approvals and posts begin under it too."""
    p = await projects.get_project(db, brand, pid, lock=True)
    if p.state == "archived":
        return p, False
    if why := await reasons(db, brand, pid):
        text = ", and ".join(WORDS[w] for w in why)
        raise StudioError(409, "project_in_use", f"This project cannot be archived: {text}.")
    p.state = "archived"
    p.updated_at = func.now()
    await db.flush()
    await db.refresh(p)
    return p, True


async def restore(db: AsyncSession, brand: str, pid: str) -> tuple[StudioProject, bool]:
    p = await projects.get_project(db, brand, pid, lock=True)
    if p.state == "active":
        return p, False
    p.state = "active"
    p.updated_at = func.now()
    await db.flush()
    await db.refresh(p)
    return p, True
