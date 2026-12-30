"""Projects, immutable revisions and approvals.

An approval names one person and binds exact bytes and text: the video, cover and other media by
SHA-256, and the title and caption of every destination. A new revision ends it, so nothing that
was changed after the approval can be published under it.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import anyio.to_thread
from sqlalchemy import Date, cast, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioLibraryItem,
    StudioProject,
    StudioRevision,
    StudioSocialAccount,
)
from app.schemas.studio import ExpectsApproval
from app.studio import compose
from app.studio.documents import (
    asset_refs,
    hash_obj,
    lengths_of,
    timeline_assets,
    validate_timeline,
)
from app.studio.errors import StudioError
from app.studio.platforms import rules

TODAY = cast(func.timezone("Asia/Kolkata", func.now()), Date)
POST_TYPES = {
    "instagram": ("reel", "image", "carousel", "story"),
    "youtube": ("video", "short"),
    "threads": ("text", "image", "video", "carousel"),
}
VIDEO_TYPES = frozenset({"reel", "video", "short"})


class _Unset:
    pass


UNSET: Any = _Unset()


def said(body: ExpectsApproval) -> uuid.UUID | None:
    """Which approval the person saw, or UNSET when the request does not say."""
    return body.expect_approval if "expect_approval" in body.model_fields_set else UNSET


# --- reading ---------------------------------------------------------------------------------


async def get_project(
    db: AsyncSession, brand: str, project_id: str, *, lock: bool = False, active: bool = False
) -> StudioProject:
    q = select(StudioProject).where(StudioProject.brand_id == brand, StudioProject.id == project_id)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    p = await db.scalar(q)
    if p is None:
        raise StudioError(404, "project_not_found", "Project not found.")
    if active and p.state != "active":
        raise StudioError(409, "project_archived", "An archived project is read-only.")
    return p


async def get_revision(
    db: AsyncSession, brand: str, project_id: str, number: int
) -> StudioRevision:
    r = await db.get(StudioRevision, (brand, project_id, number))
    if r is None:
        raise StudioError(404, "revision_not_found", "Revision not found.")
    return r


async def get_assets(
    db: AsyncSession, brand: str, project_id: str, ids: Sequence[str] | None = None
) -> dict[str, StudioAsset]:
    q = select(StudioAsset).where(
        StudioAsset.brand_id == brand, StudioAsset.project_id == project_id
    )
    if ids is not None:
        q = q.where(StudioAsset.id.in_(ids))
    found = {a.id: a for a in await db.scalars(q.order_by(StudioAsset.id))}
    if ids is not None and (missing := [i for i in ids if i not in found]):
        raise StudioError(404, "asset_not_found", f"Asset {missing[0]} is not in this project.")
    return found


def _cursor(p: StudioProject) -> str:
    return base64.urlsafe_b64encode(f"{p.updated_at.isoformat()}|{p.id}".encode()).decode()


async def list_projects(
    db: AsyncSession, brand: str, *, state: str, cursor: str | None, limit: int
) -> tuple[list[tuple[StudioProject, StudioRevision]], str | None]:
    """Newest change first, without timelines."""
    q = (
        select(StudioProject, StudioRevision)
        .join(
            StudioRevision,
            (StudioRevision.brand_id == StudioProject.brand_id)
            & (StudioRevision.project_id == StudioProject.id)
            & (StudioRevision.number == StudioProject.current_revision),
        )
        .options(*_no_documents())
        .where(StudioProject.brand_id == brand, StudioProject.state == state)
    )
    if cursor:
        try:
            at, _, pid = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
            after = (datetime.fromisoformat(at), pid)
        except (ValueError, binascii.Error):
            raise StudioError(422, "invalid_cursor", "Invalid cursor.") from None
        q = q.where(tuple_(StudioProject.updated_at, StudioProject.id) < after)
    rows = (
        await db.execute(
            q.order_by(StudioProject.updated_at.desc(), StudioProject.id.desc()).limit(limit + 1)
        )
    ).all()
    page = [(r[0], r[1]) for r in rows[:limit]]
    return page, _cursor(page[-1][0]) if len(rows) > limit else None


def _no_documents() -> list[Any]:
    from sqlalchemy.orm import defer

    return [
        defer(StudioRevision.timeline, raiseload=True),
        defer(StudioRevision.asset_hashes, raiseload=True),
    ]


async def list_revisions(
    db: AsyncSession, brand: str, project_id: str, *, before: int | None, limit: int
) -> list[StudioRevision]:
    q = (
        select(StudioRevision)
        .options(*_no_documents())
        .where(StudioRevision.brand_id == brand, StudioRevision.project_id == project_id)
    )
    if before is not None:
        q = q.where(StudioRevision.number < before)
    return list(await db.scalars(q.order_by(StudioRevision.number.desc()).limit(limit)))


# --- revisions -------------------------------------------------------------------------------


def visual_of(
    video: str | None, timeline: dict[str, Any] | None = None,
    assets: dict[str, str] | None = None, frame_edit: dict[str, Any] | None = None,
) -> str:  # fmt: skip
    """The fingerprint of picture and sound. With a video alone: that video, unedited."""
    return hash_obj(
        {"video": video, "timeline": timeline, "assets": assets or {}, "frameEdit": frame_edit}
    )


async def new_revision(
    db: AsyncSession,
    *,
    brand: str,
    project_id: str,
    number: int,
    title: str,
    caption: str,
    video_asset_id: str | None,
    cover_asset_id: str | None,
    timeline: dict[str, Any] | None,
    timeline_validation: str,
    frame_edit: dict[str, Any] | None,
    original_visual_hash: str | None,
    note: str,
    actor: uuid.UUID | None,
) -> StudioRevision:
    used = {a for a in (video_asset_id, cover_asset_id) if a}
    in_timeline = timeline_assets(timeline) if timeline else set()
    assets = await get_assets(db, brand, project_id, sorted(used | in_timeline))
    hashes = {k: a.sha256 for k, a in assets.items()}
    shown = compose.shown(timeline) if timeline else None
    seen = {r for c in shown["clips"] for r in asset_refs(c)} if shown else set()
    visual = visual_of(
        hashes[video_asset_id] if video_asset_id else None,
        shown, {k: hashes[k] for k in sorted(seen)}, frame_edit,
    )  # fmt: skip
    content = hash_obj(
        {
            "title": title,
            "caption": caption,
            "cover": hashes[cover_asset_id] if cover_asset_id else None,
            "timeline": timeline,
            "visual": visual,
        }
    )
    return StudioRevision(
        brand_id=brand,
        project_id=project_id,
        number=number,
        title=title,
        caption=caption,
        video_asset_id=video_asset_id,
        cover_asset_id=cover_asset_id,
        timeline=timeline,
        timeline_validation=timeline_validation,
        frame_edit=frame_edit,
        # Unchanged picture and sound: the original video is the export, nothing re-renders.
        render_required=video_asset_id is None
        or (original_visual_hash is not None and visual != original_visual_hash),
        asset_hashes=hashes,
        visual_hash=visual,
        content_hash=content,
        note=note,
        created_by=actor,
    )


def _words(t: dict[str, Any]) -> tuple[str, str, str | None]:
    """(title, caption with hashtags, cover) of a schema 5 timeline."""
    return t["name"], post_text(t), t.get("coverAssetId")


def post_text(t: dict[str, Any]) -> str:
    return "\n\n".join(x for x in (t["caption"].strip(), t.get("hashtags", "").strip()) if x)


async def revise(
    db: AsyncSession,
    brand: str,
    project_id: str,
    *,
    base_revision: int,
    actor: uuid.UUID | None,
    title: str = UNSET,
    caption: str = UNSET,
    video_asset_id: str = UNSET,
    cover_asset_id: str | None = UNSET,
    timeline: dict[str, Any] | None = UNSET,
    frame_edit: dict[str, Any] | None = UNSET,
    note: str = "",
    expect_approval: uuid.UUID | None = UNSET,
) -> tuple[StudioRevision, bool, list[uuid.UUID]]:
    """(revision, created, ended approvals) in the caller's transaction. An edit based on an
    older revision is refused, so two editors never overwrite each other silently; an edit that
    would end another approval than `expect_approval` is refused too."""
    p = await get_project(db, brand, project_id, lock=True, active=True)
    if p.current_revision != base_revision:
        raise StudioError(
            409, "revision_conflict", f"The project is at revision {p.current_revision}; reload it."
        )
    cur = await get_revision(db, brand, project_id, base_revision)
    validation = cur.timeline_validation
    video = cur.video_asset_id if video_asset_id is UNSET else video_asset_id
    if cur.timeline is None and video is not None:  # it may have got another video since
        assets = await get_assets(db, brand, project_id, [video])
        untouched = visual_of(assets[video].sha256)
    else:
        first = cur if base_revision == 1 else await get_revision(db, brand, project_id, 1)
        untouched = first.visual_hash
    if timeline is UNSET:
        timeline = cur.timeline
    elif timeline is None:
        if cur.timeline is not None:
            raise StudioError(422, "timeline_required", "A native project keeps its timeline.")
    else:
        if cur.timeline is None:
            raise StudioError(422, "flattened_project", "A flattened video has no native timeline.")
        known = await get_assets(db, brand, project_id)
        validation = await anyio.to_thread.run_sync(  # a long one takes its time
            validate_timeline, timeline, brand, project_id, set(known), lengths_of(known)
        )
        compose.check_locks(cur.timeline, timeline)
        if timeline["schema"] == 5:
            # The editor keeps the post's words and cover in the document; they follow from there.
            new, was = _words(timeline), _words(cur.timeline)
            title = new[0] if title is UNSET and new[0] != was[0] else title
            caption = new[1] if caption is UNSET and new[1] != was[1] else caption
            if cover_asset_id is UNSET and new[2] != was[2]:
                cover_asset_id = new[2]
    if cover_asset_id is not UNSET and cover_asset_id is not None:
        cover = (await get_assets(db, brand, project_id, [cover_asset_id]))[cover_asset_id]
        if not cover.media_type.startswith("image/"):
            raise StudioError(422, "invalid_cover", "The cover must be an image.")
    rev = await new_revision(
        db,
        brand=brand,
        project_id=project_id,
        number=base_revision + 1,
        title=cur.title if title is UNSET else title,
        caption=cur.caption if caption is UNSET else caption,
        video_asset_id=video,
        cover_asset_id=cur.cover_asset_id if cover_asset_id is UNSET else cover_asset_id,
        timeline=timeline,
        timeline_validation=validation,
        frame_edit=cur.frame_edit if frame_edit is UNSET else frame_edit,
        original_visual_hash=untouched,
        note=note,
        actor=actor,
    )
    if rev.content_hash == cur.content_hash:
        return cur, False, []
    await _expect(db, brand, project_id, expect_approval)
    db.add(rev)
    p.current_revision = rev.number
    p.updated_at = func.now()
    await db.flush()
    ended = await end_approvals(db, brand, project_id, actor, "invalidated", "content_changed")
    await _release(db, ended, actor)
    await db.refresh(rev)
    return rev, True, ended


# --- approvals -------------------------------------------------------------------------------


async def _expect(
    db: AsyncSession, brand: str, project_id: str, expected: uuid.UUID | None
) -> None:
    """Refuse when the active approval is not the one the person saw (None: there was none).
    The caller holds the project's lock, under which approvals begin and end, so the answer stays
    true until it commits. UNSET: the caller did not say, nothing is checked."""
    if expected is UNSET:
        return
    active = await db.scalar(
        select(StudioApproval.id).where(
            StudioApproval.brand_id == brand,
            StudioApproval.project_id == project_id,
            StudioApproval.status == "active",
        )
    )
    if active == expected:
        return
    if active is None:
        text = "The approval you saw has ended meanwhile; reload the project."
    elif expected is None:
        text = "The project was approved meanwhile. This would end that approval; reload it first."
    else:
        text = "The project was approved again meanwhile; reload it first."
    raise StudioError(409, "approval_changed", text)


async def end_approvals(
    db: AsyncSession, brand: str, project_id: str, actor: uuid.UUID | None, status: str, reason: str
) -> list[uuid.UUID]:
    r = await db.execute(
        update(StudioApproval)
        .where(
            StudioApproval.brand_id == brand,
            StudioApproval.project_id == project_id,
            StudioApproval.status == "active",
        )
        .values(status=status, ended_by=actor, ended_at=func.now(), ended_reason=reason)
        .returning(StudioApproval.id)
    )
    return list(r.scalars())


async def _release(
    db: AsyncSession,
    ended: list[uuid.UUID],
    actor: uuid.UUID | None,
    replacement: StudioApproval | None = None,
) -> None:
    from app.studio import publications  # it builds on this module

    await publications.release(db, ended, actor, replacement)


def _media(a: StudioAsset) -> dict[str, Any]:
    return {
        "assetId": a.id, "sha256": a.sha256, "bytes": a.bytes, "mediaType": a.media_type,
    }  # fmt: skip


async def require_rights(db: AsyncSession, assets: Sequence[StudioAsset]) -> None:
    """Library files whose licence has ended cannot go into a new post."""
    paths = [a.path for a in assets if a.path.startswith("library/")]
    if not paths:
        return
    item = StudioLibraryItem
    late = await db.scalar(
        select(item.name).where(item.path.in_(paths), item.license_expires < TODAY).limit(1)
    )
    if late is not None:
        raise StudioError(409, "license_expired", f"The licence of '{late}' has ended.")


async def build_artifact(
    db: AsyncSession,
    brand: str,
    project_id: str,
    revision: int,
    *,
    video_asset_id: str | None,
    destinations: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], list[StudioAsset]]:
    """What an approval of this revision covers, and the files whose bytes must be verified."""
    p = await get_project(db, brand, project_id, active=True)
    if p.current_revision != revision:
        raise StudioError(
            409, "revision_conflict", f"The project is at revision {p.current_revision}; reload it."
        )
    rev = await get_revision(db, brand, project_id, revision)
    assets = await get_assets(db, brand, project_id)
    needs_video = any(
        d["post_type"] in (*VIDEO_TYPES, "story") and not d["media_asset_ids"] for d in destinations
    )
    video: StudioAsset | None = None
    if needs_video:
        chosen = video_asset_id or (None if rev.render_required else rev.video_asset_id)
        video = assets.get(chosen) if chosen else None
        fits = video is not None and (
            video.visual_hash == rev.visual_hash
            if video.role == "export"
            else video.id == rev.video_asset_id and not rev.render_required
        )
        if not fits:
            raise StudioError(
                409, "render_required", "Export this exact revision first, then approve the export."
            )
    cover = assets[rev.cover_asset_id] if rev.cover_asset_id else None
    used: dict[str, StudioAsset] = {a.id: a for a in (video, cover) if a is not None}
    out: list[dict[str, Any]] = []
    seen: set[uuid.UUID] = set()
    for d in destinations:
        account = await db.scalar(
            select(StudioSocialAccount).where(
                StudioSocialAccount.brand_id == brand, StudioSocialAccount.id == d["account_id"]
            )
        )
        if account is None:
            raise StudioError(404, "account_not_found", "This account is not connected here.")
        if account.status != "connected":
            raise StudioError(409, "account_unavailable", f"Reconnect {account.username} first.")
        if account.id in seen:
            raise StudioError(422, "duplicate_destination", "Each account can be used once.")
        seen.add(account.id)
        if d["post_type"] not in POST_TYPES[account.platform]:
            allowed = ", ".join(POST_TYPES[account.platform])
            raise StudioError(
                422, "unsupported_post_type", f"{account.platform} supports: {allowed}."
            )
        media = []
        for aid in d["media_asset_ids"]:
            if aid not in assets:
                raise StudioError(404, "asset_not_found", f"Asset {aid} is not in this project.")
            if (assets[aid].meta or {}).get("versionOf"):
                raise StudioError(
                    422, "download_only", "This is a copy to download; post the export itself."
                )
            used[aid] = assets[aid]
            media.append(_media(assets[aid]))
        dest: dict[str, Any] = {
            "accountId": str(account.id),
            "platform": account.platform,
            "externalId": account.external_id,
            "username": account.username,
            "postType": d["post_type"],
            "title": rev.title if d["title"] is None else d["title"],
            "caption": rev.caption if d["caption"] is None else d["caption"],
            "options": d["options"],
            "media": media,
        }
        rules.check(dest, _media(video) if video else None, _media(cover) if cover else None)
        for m in media or ([_media(video)] if video else []):
            facts = (assets[m["assetId"]].meta or {}).get("media")
            if facts:
                rules.check_facts(m, facts, account.platform, d["post_type"])
        out.append(dest)
    await require_rights(db, [assets[i] for i in {*rev.asset_hashes, *used} if i in assets])
    artifact = {
        "version": 1,
        "brand": brand,
        "projectId": project_id,
        "revision": revision,
        "contentHash": rev.content_hash,
        "title": rev.title,
        "caption": rev.caption,
        "video": _media(video) if video else None,
        "cover": _media(cover) if cover else None,
        "destinations": sorted(out, key=lambda x: str(x["accountId"])),
    }
    return artifact, list(used.values())


async def approve(
    db: AsyncSession,
    artifact: dict[str, Any],
    actor: uuid.UUID,
    expect_approval: uuid.UUID | None = UNSET,
) -> tuple[StudioApproval, list[uuid.UUID]]:
    """Store an approval whose files were just verified. The revision is checked again under the
    project's lock, so an edit made meanwhile wins and the approval is refused."""
    brand, pid, number = artifact["brand"], artifact["projectId"], artifact["revision"]
    p = await get_project(db, brand, pid, lock=True, active=True)
    if p.current_revision != number:
        raise StudioError(409, "revision_conflict", "The project changed while it was approved.")
    await _expect(db, brand, pid, expect_approval)
    ended = await end_approvals(db, brand, pid, actor, "invalidated", "replaced")
    a = StudioApproval(
        brand_id=brand,
        project_id=pid,
        revision=number,
        artifact=artifact,
        artifact_hash=hash_obj(artifact),
        approved_by=actor,
    )
    db.add(a)
    await db.flush()
    await db.refresh(a)
    await _release(db, ended, actor, a)
    return a, ended


async def withdraw(
    db: AsyncSession, brand: str, project_id: str, approval_id: uuid.UUID, actor: uuid.UUID
) -> StudioApproval:
    await get_project(db, brand, project_id, lock=True)
    a = await db.scalar(
        select(StudioApproval).where(
            StudioApproval.brand_id == brand,
            StudioApproval.project_id == project_id,
            StudioApproval.id == approval_id,
        )
    )
    if a is None:
        raise StudioError(404, "approval_not_found", "Approval not found.")
    if a.status != "active":
        raise StudioError(409, "approval_ended", f"The approval is already {a.status}.")
    await _release(
        db, await end_approvals(db, brand, project_id, actor, "withdrawn", "withdrawn"), actor
    )
    await db.refresh(a)
    return a
