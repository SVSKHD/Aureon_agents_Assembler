"""Register a finished project folder: projects/<brand>/<folder>/manifest.json (manifest v1).

`inspect` reads and hashes the files (blocking, outside any transaction); `register` stores the
result in one short transaction. Files are registered where they are and never rewritten.
Importing the same folder again returns the existing project; changed content under a known
folder or project ID is refused, because approved and published bytes must stay what they were.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioProject
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import creative_delivery, documents
from app.studio.documents import MAX_CAPTION, MAX_JSON, Manifest, hash_obj
from app.studio.errors import StudioError
from app.studio.files import StudioFiles, media_type_for
from app.studio.media import PROBED
from app.studio.projects import new_revision
from app.studio.run import JobRun, Outcome

VIDEO_EXT = (".mp4", ".webm", ".mov")
COVER_EXT = (".jpg", ".jpeg", ".png", ".webp")
SINGLE = ("original_video", "cover", "caption")


@dataclass(frozen=True, slots=True)
class Inspected:
    manifest: Manifest
    assets: list[dict[str, Any]]
    timeline: dict[str, Any] | None
    validation: str
    caption: str
    import_hash: str


def _bad(code: str, message: str) -> StudioError:
    return StudioError(422, code, message)


def folder_path(brand: str, folder: str) -> str:
    return f"projects/{brand}/{folder}"


def inspect(files: StudioFiles, brand: str, folder: str) -> Inspected:
    base = folder_path(brand, folder)
    files.exists_dir(base)
    try:
        manifest = Manifest.model_validate(
            documents.parse_json(files.read(f"{base}/manifest.json", MAX_JSON))
        )
    except ValidationError as exc:
        where = ".".join(str(p) for p in exc.errors()[0]["loc"])[:120]
        raise _bad("invalid_manifest", f"manifest.json is invalid at '{where}'.") from None
    if manifest.brand_id != brand:
        raise _bad("identity_mismatch", "The manifest names another brand.")
    ids = [a.id for a in manifest.assets]
    paths = [a.path for a in manifest.assets]
    if len(set(ids)) != len(ids) or len(set(paths)) != len(paths):
        raise _bad("duplicate_asset", "Asset IDs and paths must be unique.")
    total = 0
    roles: dict[str, str] = {}
    for a in manifest.assets:
        ext = PurePosixPath(a.path).suffix.lower()
        if a.role == "original_video" and ext not in VIDEO_EXT:
            raise _bad("invalid_media", "The original video must be MP4, WebM or MOV.")
        if a.role == "cover" and ext not in COVER_EXT:
            raise _bad("invalid_media", "The cover must be JPG, PNG or WebP.")
        if a.role in SINGLE and roles.setdefault(a.role, a.id) != a.id:
            raise _bad("duplicate_asset", f"Only one {a.role} is accepted.")
        with files.open(f"{base}/{a.path}") as fd:
            size = os.fstat(fd).st_size
        if size == 0:
            raise _bad("empty_asset", f"Asset {a.id} is empty.")
        total += size
    if "original_video" not in roles and not manifest.native_project:
        raise _bad("missing_video", "Register an original video or a native project.")
    if total > files.import_max:  # known before anything is hashed
        raise StudioError(413, "import_too_large", "The folder exceeds the import size limit.")
    assets: list[dict[str, Any]] = []
    for a in manifest.assets:
        path = f"{base}/{a.path}"
        found = files.hash(path)
        if a.sha256 and a.sha256 != found.sha256:
            raise _bad("checksum_mismatch", f"Asset {a.id} does not match its checksum.")
        assets.append(
            {
                "id": a.id,
                "path": path,
                "role": a.role,
                "media_type": media_type_for(a.path),
                "sha256": found.sha256,
                "bytes": found.identity.size,
                "mtime_ns": found.identity.mtime_ns,
                "inode": found.identity.inode,
                "license": a.license,
                "attribution": a.attribution,
            }
        )
    timeline, validation = None, "flattened"
    if manifest.native_project:
        timeline = documents.parse_json(files.read(f"{base}/{manifest.native_project}", MAX_JSON))
        validation = documents.validate_timeline(timeline, brand, manifest.project_id, set(ids))
    caption = manifest.caption
    if not caption and "caption" in roles:
        path = next(a["path"] for a in assets if a["role"] == "caption")
        try:
            caption = files.read(path, 4 * MAX_CAPTION).decode("utf-8")
        except UnicodeDecodeError:
            raise _bad("invalid_caption", "The caption file must be UTF-8.") from None
    if len(caption) > MAX_CAPTION:
        raise _bad("invalid_caption", "The caption is too long.")
    documents.check_shape([caption, manifest.model_dump()])
    import_hash = hash_obj(
        {
            "manifest": manifest.model_dump(),
            "assets": [[a["id"], a["sha256"]] for a in assets],
            "timeline": timeline,
            "caption": caption,
        }
    )
    return Inspected(manifest, assets, timeline, validation, caption, import_hash)


async def register(
    db: AsyncSession, brand: str, folder: str, found: Inspected, actor: uuid.UUID | None
) -> tuple[str, bool]:
    """(project id, created) in the caller's transaction."""
    pid = found.manifest.project_id
    existing = list(
        await db.scalars(
            select(StudioProject).where(
                StudioProject.brand_id == brand,
                or_(StudioProject.id == pid, StudioProject.folder == folder),
            )
        )
    )
    if existing:
        p = existing[0]
        same = len(existing) == 1 and p.id == pid and p.folder == folder
        if not same or p.import_hash != found.import_hash:
            raise StudioError(
                409,
                "import_conflict",
                "This project ID or folder is registered with other content. Use a new folder and "
                "project ID, or add the changed files to the project as new assets.",
            )
        return pid, False
    db.add(
        StudioProject(
            brand_id=brand, id=pid, folder=folder, import_hash=found.import_hash, created_by=actor
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        raise StudioError(409, "import_conflict", "The project was just imported.") from None
    for a in found.assets:
        db.add(StudioAsset(brand_id=brand, project_id=pid, created_by=actor, **a))
    await db.flush()
    roles = {a["role"]: a["id"] for a in found.assets}
    db.add(
        await new_revision(
            db,
            brand=brand,
            project_id=pid,
            number=1,
            title=found.manifest.title,
            caption=found.caption,
            video_asset_id=roles.get("original_video"),
            cover_asset_id=roles.get("cover"),
            timeline=found.timeline,
            timeline_validation=found.validation,
            frame_edit=None,
            original_visual_hash=None,
            note="Imported",
            actor=actor,
        )
    )
    await db.flush()
    return pid, True


async def run_import(run: JobRun) -> Outcome:
    return await import_folder(run, str(run.job.payload["folder"]))


async def import_folder(
    run: JobRun, folder: str, project_id: str | None = None, *,
    delivery_profile: str | None = None,
) -> Outcome:  # fmt: skip
    """`project_id`: the only project the folder may contain."""
    brand = run.job.brand_id
    found = await asyncio.to_thread(inspect, run.files, brand, folder)
    if project_id is not None and found.manifest.project_id != project_id:
        raise _bad("identity_mismatch", "The manifest names another project.")
    if delivery_profile == creative_delivery.PROFILE:
        await asyncio.to_thread(
            creative_delivery.validate_delivery, found.manifest, found.timeline, found.caption
        )
    for a in found.assets:
        if a["media_type"].startswith(PROBED):
            run.check()
            try:
                facts = await run.tools.probe(run.files.path(a["path"]), a["media_type"])
            except StudioError as exc:
                if exc.status >= 500 or a["role"] in ("original_video", "cover"):
                    raise
                continue  # kept as a file; it is refused where its facts are needed
            a["meta"] = {"media": facts}
    if delivery_profile == creative_delivery.PROFILE:
        assert found.timeline is not None  # checked before probing
        original = next(a for a in found.assets if a["role"] == "original_video")
        creative_delivery.validate_export_facts(
            found.timeline, original.get("meta", {}).get("media", {})
        )
        creative_delivery.validate_source_facts(found.timeline, found.assets, original)

    async def apply(db: AsyncSession) -> dict[str, Any]:
        pid, created = await register(db, brand, folder, found, run.job.created_by)
        if created:
            audit.record(
                db,
                "studio.project_imported",
                ClientInfo(),
                actor_user_id=run.job.created_by,
                details={"brand": brand, "project": pid, "job": str(run.job.id)},
            )
        return {"project_id": pid, "created": created}

    return Outcome({}, apply)
