"""Register a finished project folder: projects/<brand>/<folder>/manifest.json (manifest v1), or
the editor's own package with claude-project.json (see claude_project.py).

`inspect` reads and hashes the files (blocking, outside any transaction); `register` stores the
result in one short transaction. Files are registered where they are and never rewritten.
Importing the same folder again returns the existing project; changed content under a known
folder or project ID is refused, because approved and published bytes must stay what they were.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioProject
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import claude_project, creative_delivery, documents
from app.studio.documents import MAX_CAPTION, MAX_JSON, Manifest, hash_obj
from app.studio.errors import StudioError
from app.studio.files import StudioFiles, media_type_for
from app.studio.media import PROBED
from app.studio.projects import new_revision, post_text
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
    package: claude_project.Checked | None = None  # its timeline needs the media facts


def _bad(code: str, message: str) -> StudioError:
    return StudioError(422, code, message)


def folder_path(brand: str, folder: str) -> str:
    return f"projects/{brand}/{folder}"


def _describe(
    files: StudioFiles, brand: str, folder: str, project_id: str | None
) -> tuple[Manifest, claude_project.Checked | None]:
    base = folder_path(brand, folder)

    def there(path: str) -> bool:
        try:
            with files.open(f"{base}/{path}"):
                return True
        except StudioError as exc:
            if exc.code == "file_not_found":
                return False
            raise

    if not there("manifest.json") and there(claude_project.NAME):
        package = claude_project.parse(
            files.read(f"{base}/{claude_project.NAME}", claude_project.MAX_BYTES)
        )
        checked = claude_project.check(package, project_id or f"prj_{folder}", there)
        return checked.manifest, checked
    try:
        return Manifest.model_validate(
            documents.parse_json(files.read(f"{base}/manifest.json", MAX_JSON))
        ), None
    except ValidationError as exc:
        where = ".".join(str(p) for p in exc.errors()[0]["loc"])[:120]
        raise _bad("invalid_manifest", f"manifest.json is invalid at '{where}'.") from None


def inspect(
    files: StudioFiles, brand: str, folder: str, project_id: str | None = None
) -> Inspected:
    """`project_id` names the project of an editor package, which has no ID of its own."""
    base = folder_path(brand, folder)
    files.exists_dir(base)
    manifest, package = _describe(files, brand, folder, project_id)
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
    if "original_video" not in roles and not manifest.native_project and not package:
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
    if not caption and timeline is not None and timeline["schema"] == 5:
        caption = post_text(timeline)
    if len(caption) > MAX_CAPTION:
        raise _bad("invalid_caption", "The caption is too long.")
    documents.check_shape([caption, manifest.model_dump()])
    import_hash = hash_obj(
        {
            "manifest": manifest.model_dump(),
            "assets": [[a["id"], a["sha256"]] for a in assets],
            "timeline": timeline,
            "caption": caption,
            **({"package": package.package.model_dump(by_alias=True)} if package else {}),
        }
    )
    return Inspected(manifest, assets, timeline, validation, caption, import_hash, package)


def convert(found: Inspected, delivery: str | None = None) -> Inspected:
    """The timeline as Studio keeps it, once the media facts are known: an editor package gets one,
    and a new creative delivery is told by Studio, not by the model, where it came from."""
    m = found.manifest
    if found.package is not None:
        timeline = claude_project.build(found.package, found.assets)
    elif delivery == creative_delivery.PROFILE and found.timeline is not None:
        base = found.assets[0]["path"].removesuffix(m.assets[0].path)
        sources = [
            {"path": a["path"].removeprefix(base)[:400], "bytes": a["bytes"], "sha256": a["sha256"]}
            for a in found.assets
            if a["role"] == "source"
        ]
        video = next(a["id"] for a in found.assets if a["role"] == "original_video")
        now = claude_project.now_text()
        origin = claude_project.origin_of("generated", now, sources, [], originalVideoId=video)
        timeline = {**found.timeline, "origin": origin}
    elif found.timeline is not None and found.timeline["schema"] == 5:
        timeline = found.timeline
    else:
        return found
    media = {a["id"]: (a.get("meta") or {}).get("media") or {} for a in found.assets}
    seconds = {k: m["seconds"] for k, m in media.items() if m.get("seconds")}
    validation = documents.validate_timeline(
        timeline, m.brand_id, m.project_id, set(media), seconds
    )
    told = found.package is not None or delivery == creative_delivery.PROFILE
    caption = post_text(timeline) if told else found.caption
    return replace(found, timeline=timeline, validation=validation, caption=caption)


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
    found = await asyncio.to_thread(inspect, run.files, brand, folder, project_id)
    if project_id is not None and found.manifest.project_id != project_id:
        raise _bad("identity_mismatch", "The manifest names another project.")
    profile = delivery_profile if delivery_profile in creative_delivery.PROFILES else None

    def check_delivery() -> None:
        m, timeline = found.manifest, found.timeline
        if found.package is not None:  # its timeline is the native project
            m = m.model_copy(update={"native_project": claude_project.NAME})
        elif not m.native_project:
            timeline = None
        creative_delivery.validate_delivery(m, timeline, found.caption, str(profile))

    if profile and found.package is None:  # said before the media is read
        await asyncio.to_thread(check_delivery)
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
    found = await asyncio.to_thread(convert, found, profile)
    if profile:
        if found.package is not None:
            await asyncio.to_thread(check_delivery)
        assert found.timeline is not None  # checked before probing
        original = next(a for a in found.assets if a["role"] == "original_video")
        creative_delivery.validate_export_facts(
            found.timeline, original.get("meta", {}).get("media", {})
        )
        await asyncio.to_thread(
            creative_delivery.validate_source_facts, found.timeline, found.assets, original
        )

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
