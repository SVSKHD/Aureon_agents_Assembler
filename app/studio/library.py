"""The library: files and templates a brand uses again (docs/54-studio.md).

A file enters from a project and is kept once per brand under its fingerprint:
`library/<brand>/<sha256[:2]>/<sha256>.<type>`. A project uses it in place: its asset points at the
same path, so nothing is copied and nothing is made or bought twice. Library files never change and
nothing deletes them; retention only ever touches a project's own videos and exports.

An item belongs to one brand. `shared` lets the other Studio brands use it, which takes the right to
approve, because their people then see the file.
"""

from __future__ import annotations

import asyncio
import shutil
import uuid
from datetime import date
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioLibraryItem
from app.studio import projects
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.files import require_available
from app.studio.rendering import record, work_dir
from app.studio.run import JobRun, Outcome

Item = StudioLibraryItem
# Which files a kind accepts, and the role they get in a project.
KINDS: dict[str, tuple[tuple[str, ...], str]] = {
    "footage": (("video/",), "scene"), "motion": (("video/", "image/"), "scene"),
    "image": (("image/",), "image"), "logo": (("image/",), "image"),
    "music": (("audio/",), "music"), "sound_effect": (("audio/",), "sound_effect"),
    "model": (("model/",), "model"),
    "blender": (("application/x-blender", "application/x-python"), "source"),
    "other": (("",), "other"),
}  # fmt: skip


def check_kind(kind: str, asset: StudioAsset) -> None:
    if not asset.media_type.startswith(KINDS[kind][0]):
        raise StudioError(422, "wrong_kind", f"A {asset.media_type} file is no {kind}.")


def visible(brand: str) -> Select[tuple[StudioLibraryItem]]:
    """The brand's own items and what others share."""
    return select(Item).where(or_(Item.brand_id == brand, Item.shared.is_(True)))


async def get(
    db: AsyncSession, brand: str, item_id: uuid.UUID, *, own: bool = False, lock: bool = False
) -> StudioLibraryItem:
    q = visible(brand).where(Item.id == item_id)
    if own:
        q = q.where(Item.brand_id == brand)
    item = await db.scalar(q.with_for_update() if lock else q)
    if item is None:
        raise StudioError(404, "library_item_not_found", "There is no such library item.")
    return item


async def search(
    db: AsyncSession, brand: str, *, kind: str | None, tag: str | None, words: str | None,
    retired: bool, offset: int, limit: int,
) -> tuple[int, list[StudioLibraryItem]]:  # fmt: skip
    q = visible(brand).where(Item.retired.is_(retired))
    if kind:
        q = q.where(Item.kind == kind)
    if tag:
        q = q.where(Item.tags.contains([tag]))
    if words:
        q = q.where(Item.name.icontains(words, autoescape=True))
    total = await db.scalar(select(func.count()).select_from(q.subquery()))
    rows = await db.scalars(q.order_by(Item.created_at.desc(), Item.id).offset(offset).limit(limit))
    return total or 0, list(rows)


async def find(
    db: AsyncSession, brand: str, *, sha256: str | None, recipe: dict[str, Any] | None
) -> StudioLibraryItem | None:
    """Was this file, or this animation with these settings, made before?"""
    q = visible(brand).where(Item.retired.is_(False))
    q = q.where(Item.sha256 == sha256) if sha256 else q.where(Item.recipe_key == hash_obj(recipe))
    return (await db.scalars(q.order_by(Item.brand_id != brand, Item.created_at).limit(1))).first()


async def used_in(db: AsyncSession, brand: str, item: StudioLibraryItem) -> list[str]:
    """The brand's projects that use this file."""
    if item.path is None:
        return []
    a = StudioAsset
    q = select(a.project_id).where(a.brand_id == brand, a.path == item.path).distinct()
    return sorted(await db.scalars(q))


async def run_library(run: JobRun) -> Outcome:
    """Copy one file of a project into the library, unless the brand has it already."""
    p, brand, pid = run.job.payload, run.job.brand_id, str(run.job.project_id)
    async with run.maker() as db:
        a = (await projects.get_assets(db, brand, pid, [p["asset_id"]]))[p["asset_id"]]
        db.expunge_all()
    require_available(a)
    check_kind(p["kind"], a)
    suffix = PurePosixPath(a.path).suffix.lower()
    path = f"library/{brand}/{a.sha256[:2]}/{a.sha256}{suffix}"

    async def existing(db: AsyncSession) -> StudioLibraryItem | None:
        q = select(Item).where(Item.brand_id == brand, Item.sha256 == a.sha256)
        return (await db.scalars(q)).first()

    async with run.maker() as db:
        had = await existing(db)
        if had is not None:
            return Outcome({"item_id": str(had.id), "reused": True})
    await asyncio.to_thread(run.files.require_space, a.bytes)
    async with work_dir(run) as work:

        def copy() -> Any:
            shutil.copyfile(run.files.path(a.path), work / "file", follow_symlinks=False)
            run.check()
            found = run.files.hash_file(work / "file")
            if found != a.sha256:
                raise StudioError(409, "asset_changed", f"Asset {a.id} is not the registered file.")
            return run.files.adopt(work / "file", path)

        found = await asyncio.to_thread(copy)

    async def apply(db: AsyncSession) -> dict[str, Any]:
        made = await db.scalar(
            insert(Item)
            .values(
                brand_id=brand, kind=p["kind"], name=p["name"], tags=p["tags"], path=path,
                media_type=a.media_type, sha256=a.sha256, bytes=found.identity.size,
                mtime_ns=found.identity.mtime_ns, inode=found.identity.inode,
                media=(a.meta or {}).get("media"), rights=p["rights"],
                license=p["license"] or a.license, attribution=p["attribution"] or a.attribution,
                license_expires=date.fromisoformat(p["license_expires"])
                if p["license_expires"] else None,
                source_id=uuid.UUID(p["source_id"]) if p["source_id"] else None,
                recipe=p["recipe"], recipe_key=hash_obj(p["recipe"]) if p["recipe"] else None,
                origin={"project": pid, "asset": a.id}, created_by=run.job.created_by,
            )
            .on_conflict_do_nothing(constraint="uq_library_items_brand_id_sha256")
            .returning(Item.id)
        )  # fmt: skip
        if made is None:  # another project brought the same file meanwhile
            had = await existing(db)
            assert had is not None
            return {"item_id": str(had.id), "reused": True}
        record(run, "library_added", item=str(made), sha256=a.sha256, rights=p["rights"])(db)
        return {"item_id": str(made), "reused": False}

    return Outcome({}, apply)


async def attach(
    db: AsyncSession, brand: str, pid: str, item: StudioLibraryItem, *, asset_id: str | None,
    actor: uuid.UUID,
) -> tuple[StudioAsset, bool]:  # fmt: skip
    """Make the item an asset of the project, once. No file is copied."""
    await projects.get_project(db, brand, pid, lock=True, active=True)
    if item.path is None:
        raise StudioError(422, "is_template", "A template is used through its edits.")
    assets = await projects.get_assets(db, brand, pid)
    for a in assets.values():
        if a.path == item.path:
            return a, False
    if item.retired:
        raise StudioError(409, "library_item_retired", "This item is not offered any more.")
    if item.license_expires is not None:
        today = await db.scalar(select(projects.TODAY))
        if today is not None and item.license_expires < today:
            raise StudioError(409, "license_expired", f"The licence of '{item.name}' has ended.")
    aid = asset_id or f"lib-{item.id.hex[:12]}"
    if aid in assets:
        raise StudioError(409, "duplicate_asset", f"Asset {aid} already exists.")
    a = StudioAsset(
        brand_id=brand, project_id=pid, id=aid, path=item.path, role=KINDS[item.kind][1],
        origin="import", media_type=item.media_type, sha256=item.sha256, bytes=item.bytes,
        mtime_ns=item.mtime_ns, inode=item.inode, license=item.license,
        attribution=item.attribution, created_by=actor,
        meta={"library": str(item.id), **({"media": item.media} if item.media else {})},
    )  # fmt: skip
    db.add(a)
    await db.flush()
    await db.refresh(a)
    return a, True
