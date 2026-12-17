"""The music library: staging and ingest with SHA-256 dedup, listing, edits, archive, usage.

Safety rules:
- Files reach the library only through staging: streamed in 1 MiB chunks, hashed, size-capped
  (MUSIC_MAX_UPLOAD_BYTES) and checked by magic bytes before anything is stored. The final
  name is built from the SHA-256 only (`storage.master_relpath`); client text never becomes
  a path.
- New tracks are "pending": the music worker validates them with FFprobe, analyses them and
  makes the preview before they become "ready".
- Isolation: a client sees shared tracks and its own private tracks, nothing else. A client
  can only create private tracks and only edit or archive tracks it owns. Purging files is
  admin-only and refused while an active render job uses the track.
- Storage paths and storage internals never appear in `track_out`.
- Services flush; the route (or CLI) commits.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    delete,
    false,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.music import ACTIVE_JOB_STATUSES, MusicRenderJob, MusicTrack, MusicTrackUsage
from app.music import providers, storage
from app.music.contracts import MusicError, Viewer
from app.music.scopes import AUDIO_FORMATS, CATEGORIES, USAGE_CONTEXTS
from app.schemas.music import (
    LicenceOut,
    Segment,
    TrackFilters,
    TrackMetadataIn,
    TrackOut,
    TrackUpdateIn,
)

if TYPE_CHECKING:
    from fastapi import UploadFile

CHUNK = 1024 * 1024
HEAD_BYTES = 64
MAX_PAGE_SIZE = 100
FILE_MODE = 0o640
# Containers whose audio is stored under another AUDIO_FORMATS name.
_FORMAT_ALIASES = {"mp4": "m4a"}


# --- helpers ---------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _audio_format(head: bytes) -> str | None:
    from app.music import media  # written by another module; imported lazily

    kind = media.sniff(head)
    if kind is None:
        return None
    kind = _FORMAT_ALIASES.get(kind, kind)
    return kind if kind in AUDIO_FORMATS else None


def _unsupported() -> MusicError:
    return MusicError(
        "unsupported_format", "not an audio file (accepted: mp3, wav, flac, ogg, m4a)", 415
    )


def _too_large(limit: int) -> MusicError:
    return MusicError("too_large", f"file exceeds the {limit} byte upload limit", 413)


def _unlink(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _open_new(path: Path) -> IO[bytes]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    return os.fdopen(fd, "wb")


def _copy_to_staging(src: Path, dest: Path, max_bytes: int) -> tuple[str, int, bytes]:
    """Copy src -> dest in chunks; (sha256, size, head). Raises the too_large MusicError."""
    digest = hashlib.sha256()
    size = 0
    head = b""
    with src.open("rb") as fin, _open_new(dest) as fout:
        while chunk := fin.read(CHUNK):
            size += len(chunk)
            if size > max_bytes:
                raise _too_large(max_bytes)
            if len(head) < HEAD_BYTES:
                head += chunk[: HEAD_BYTES - len(head)]
            digest.update(chunk)
            fout.write(chunk)
    return digest.hexdigest(), size, head


def _hash_file(path: Path, max_bytes: int) -> tuple[str, int, bytes]:
    digest = hashlib.sha256()
    size = 0
    head = b""
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            size += len(chunk)
            if size > max_bytes:
                raise _too_large(max_bytes)
            if len(head) < HEAD_BYTES:
                head += chunk[: HEAD_BYTES - len(head)]
            digest.update(chunk)
    return digest.hexdigest(), size, head


def _read_head(path: Path) -> bytes:
    with path.open("rb") as fh:
        return fh.read(HEAD_BYTES)


def _store(staged: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    os.replace(staged, dest)
    os.chmod(dest, FILE_MODE)


def _dec(v: float | None, places: str) -> Decimal | None:
    return None if v is None else Decimal(str(v)).quantize(Decimal(places))


def _f(v: Decimal | float | None) -> float | None:
    return None if v is None else float(v)


def _like(q: str) -> str:
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _owns(track: MusicTrack, viewer: Viewer) -> bool:
    return viewer.client_id is not None and track.owner_client_id == viewer.client_id


def _confirmed_by(viewer: Viewer) -> str:
    if viewer.client_slug:
        return viewer.client_slug
    return f"admin:{viewer.user_id}" if viewer.user_id else "admin"


def visible_clause(viewer: Viewer) -> ColumnElement[bool]:
    """Shared tracks, or private tracks owned by the viewer's client. Admins see everything."""
    if viewer.is_admin:
        return true()
    if viewer.client_id is None:
        return MusicTrack.visibility == "shared"
    return or_(
        MusicTrack.visibility == "shared",
        and_(MusicTrack.visibility == "private", MusicTrack.owner_client_id == viewer.client_id),
    )


def _commercial_clause(now: datetime) -> ColumnElement[bool]:
    """SQL twin of providers.licence_problems() == [] (for list filters)."""
    ev = MusicTrack.licence_evidence
    has_ev = or_(
        func.coalesce(func.btrim(ev["document_url"].astext), "") != "",
        func.coalesce(func.btrim(ev["reference"].astext), "") != "",
    )
    rights = providers.rights_providers()
    rights_ok: ColumnElement[bool] = (
        or_(
            MusicTrack.provider.notin_(rights),
            func.coalesce(func.btrim(ev["rights_confirmed_by"].astext), "") != "",
        )
        if rights
        else true()
    )
    return and_(
        MusicTrack.provider.in_(tuple(providers.PROVIDERS)),
        MusicTrack.licence_status == "allowed",
        MusicTrack.commercial_use.is_(True),
        or_(MusicTrack.licence_expires_at.is_(None), MusicTrack.licence_expires_at > now),
        has_ev,
        rights_ok,
    )


def track_out(
    settings: Settings,
    track: MusicTrack,
    viewer: Viewer,
    *,
    with_waveform: bool = False,
    usage: tuple[int, datetime | None] | None = None,
) -> TrackOut:
    """The public view of a track. Never includes storage paths."""
    del settings  # preview URLs are relative to the API; kept for the contract
    problems = providers.licence_problems(track)
    return TrackOut(
        id=track.id,
        title=track.title,
        artist=track.artist,
        provider=track.provider,
        provider_track_id=track.provider_track_id,
        source_url=track.source_url,
        licence=LicenceOut(
            name=track.licence_name,
            url=track.licence_url,
            status=track.licence_status,
            commercial_use=bool(track.commercial_use),
            attribution_required=bool(track.attribution_required),
            attribution_text=track.attribution_text,
            expires_at=track.licence_expires_at,
            evidence=dict(track.licence_evidence or {}),
            eligible_for_commercial_use=not problems,
            problems=problems,
        ),
        instrumental=track.instrumental,
        genre=track.genre,
        moods=list(track.moods or []),
        categories=list(track.categories or []),
        tags=list(track.tags or []),
        bpm=_f(track.bpm),
        energy=_f(track.energy),
        loudness_db=_f(track.loudness_db),
        duration_ms=track.duration_ms,
        audio_format=track.audio_format,
        codec=track.codec,
        bitrate_kbps=track.bitrate_kbps,
        sample_rate=track.sample_rate,
        channels=track.channels,
        size_bytes=track.size_bytes,
        sha256=track.sha256,
        segments=[Segment.model_validate(s) for s in (track.segments or [])],
        waveform=list(track.waveform or []) if with_waveform else None,
        status=track.status,
        status_reason=track.status_reason,
        visibility=track.visibility,
        owned_by_you=_owns(track, viewer),
        preview_url=f"/api/v1/music/tracks/{track.id}/preview" if track.preview_path else None,
        usage_count=usage[0] if usage is not None else None,
        last_used_at=usage[1] if usage is not None else None,
        created_at=track.created_at,
        updated_at=track.updated_at,
    )


# --- service ---------------------------------------------------------------------------------


class LibraryService:
    def __init__(self, db: AsyncSession, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    # --- staging ---

    def _check_storage(self) -> None:
        from app.music.cleanup import write_refusal  # imported lazily (sibling module)

        reason = write_refusal(self.settings, for_render=False)
        if reason:
            raise MusicError("insufficient_storage", reason, 507)

    async def stage_upload(self, upload: UploadFile) -> tuple[Path, str, int]:
        """Stream an upload into staging; (path, sha256, size)."""
        self._check_storage()
        limit = self.settings.MUSIC_MAX_UPLOAD_BYTES
        dest = storage.new_staging_path(self.settings)
        fh = await asyncio.to_thread(_open_new, dest)
        digest = hashlib.sha256()
        size = 0
        head = b""
        try:
            try:
                while chunk := await upload.read(CHUNK):
                    size += len(chunk)
                    if size > limit:
                        raise _too_large(limit)
                    if len(head) < HEAD_BYTES:
                        head += chunk[: HEAD_BYTES - len(head)]
                        if len(head) >= HEAD_BYTES and _audio_format(head) is None:
                            raise _unsupported()
                    digest.update(chunk)
                    await asyncio.to_thread(fh.write, chunk)
            finally:
                await asyncio.to_thread(fh.close)
            if _audio_format(head) is None:
                raise _unsupported()
        except BaseException:
            _unlink(dest)
            raise
        return dest, digest.hexdigest(), size

    async def stage_inbox(self, name: str) -> tuple[Path, str, int]:
        """Copy a file from DATA_ROOT/music/inbox into staging (the inbox copy is kept)."""
        src = storage.inbox_file(self.settings, name)
        if src is None:
            raise MusicError("inbox_file_not_found", "no such file in the music inbox", 404)
        self._check_storage()
        dest = storage.new_staging_path(self.settings)
        try:
            sha, size, head = await asyncio.to_thread(
                _copy_to_staging, src, dest, self.settings.MUSIC_MAX_UPLOAD_BYTES
            )
            if _audio_format(head) is None:
                raise _unsupported()
        except BaseException:
            _unlink(dest)
            raise
        return dest, sha, size

    async def stage_url(self, url: str) -> tuple[Path, str, int]:
        """Download an https URL on a MUSIC_IMPORT_HOSTS host into staging."""
        hosts = list(self.settings.MUSIC_IMPORT_HOSTS)
        if not hosts:
            raise MusicError(
                "url_import_disabled",
                "URL import is off (MUSIC_IMPORT_HOSTS is empty); use the inbox or an upload",
                403,
            )
        self._check_storage()
        from app.music import fetch  # written by another module; imported lazily

        limit = self.settings.MUSIC_MAX_UPLOAD_BYTES
        dest = storage.new_staging_path(self.settings)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        try:
            await fetch.download(url, dest, allowed_hosts=hosts, max_bytes=limit)
            sha, size, head = await asyncio.to_thread(_hash_file, dest, limit)
            if _audio_format(head) is None:
                raise _unsupported()
        except BaseException:
            _unlink(dest)
            raise
        return dest, sha, size

    # --- ingest ---

    async def _by_sha(self, sha256: str) -> MusicTrack | None:
        return await self.db.scalar(select(MusicTrack).where(MusicTrack.sha256 == sha256))

    def _can_see(self, track: MusicTrack, viewer: Viewer) -> bool:
        return viewer.is_admin or track.visibility == "shared" or _owns(track, viewer)

    def _duplicate(self, existing: MusicTrack, viewer: Viewer) -> tuple[MusicTrack, bool]:
        # An admin gets the existing row whatever its status (an archived one stays archived).
        if self._can_see(existing, viewer) and (
            viewer.is_admin or existing.status != "archived" or _owns(existing, viewer)
        ):
            return existing, False
        # Do not disclose another client's private track.
        raise MusicError("duplicate_audio", "this audio is already in the library", 409)

    async def ingest(
        self,
        staged: Path,
        sha256: str,
        size: int,
        meta: TrackMetadataIn,
        viewer: Viewer,
    ) -> tuple[MusicTrack, bool]:
        """Store a staged file as a pending track; (track, created). The staged file is moved
        into the library or removed, whatever the outcome."""
        try:
            return await self._ingest(staged, sha256, size, meta, viewer)
        finally:
            _unlink(staged)

    async def _ingest(
        self,
        staged: Path,
        sha256: str,
        size: int,
        meta: TrackMetadataIn,
        viewer: Viewer,
    ) -> tuple[MusicTrack, bool]:
        problems = providers.validate_metadata(meta)
        if problems:
            raise MusicError("invalid_metadata", "; ".join(problems), 422)
        if not storage.SHA_RE.match(sha256):
            raise MusicError("invalid_sha256", "bad SHA-256", 422)

        owner: uuid.UUID | None = None
        if viewer.is_admin:
            visibility = meta.visibility or "shared"
            if visibility == "private":
                if viewer.client_id is None:
                    raise MusicError(
                        "private_requires_client",
                        "a private track needs an owning client; upload with that client's key",
                        422,
                    )
                owner = viewer.client_id
        else:
            if meta.visibility == "shared":
                raise MusicError(
                    "shared_requires_admin", "only an administrator can add shared tracks", 403
                )
            if viewer.client_id is None:
                raise MusicError("client_required", "uploads need a client", 403)
            visibility, owner = "private", viewer.client_id

        existing = await self._by_sha(sha256)
        if existing is not None:
            return self._duplicate(existing, viewer)
        if meta.provider_track_id:
            other = await self.db.scalar(
                select(MusicTrack).where(
                    MusicTrack.provider == meta.provider,
                    MusicTrack.provider_track_id == meta.provider_track_id,
                )
            )
            if other is not None:
                raise MusicError(
                    "duplicate_provider_track",
                    "this provider track is already in the library with different audio",
                    409,
                )

        head = await asyncio.to_thread(_read_head, staged)
        fmt = _audio_format(head)
        if fmt is None:
            raise _unsupported()
        relpath = storage.master_relpath(sha256, fmt)
        try:
            await asyncio.to_thread(_store, staged, self.settings.DATA_ROOT / relpath)
        except OSError as exc:
            raise MusicError("store_failed", "could not store the file", 500) from exc

        spec = providers.get_provider(meta.provider)
        evidence = meta.licence_evidence.model_dump(mode="json", exclude_none=True)
        if meta.rights_confirmed and not evidence.get("rights_confirmed_by"):
            evidence["rights_confirmed_by"] = _confirmed_by(viewer)
        now = _now()
        track = MusicTrack(
            title=meta.title,
            artist=meta.artist,
            provider=meta.provider,
            provider_track_id=meta.provider_track_id,
            source_url=meta.source_url,
            licence_name=meta.licence_name or spec.licence_name,
            licence_url=meta.licence_url or spec.licence_url,
            licence_status=meta.licence_status,
            licence_evidence=evidence,
            commercial_use=meta.commercial_use,
            attribution_required=meta.attribution_required,
            attribution_text=meta.attribution_text,
            licence_expires_at=meta.licence_expires_at,
            instrumental=meta.instrumental,
            genre=meta.genre,
            moods=list(meta.moods),
            categories=list(meta.categories),
            tags=list(meta.tags),
            bpm=_dec(meta.bpm, "0.01"),
            energy=_dec(meta.energy, "0.001"),
            audio_format=fmt,
            size_bytes=size,
            sha256=sha256,
            storage_path=relpath,
            status="pending",
            visibility=visibility,
            owner_client_id=owner,
            created_by_user=viewer.user_id,
            created_by_client=viewer.client_id,
            created_at=now,
            updated_at=now,
        )
        try:
            async with self.db.begin_nested():
                self.db.add(track)
                await self.db.flush()
        except IntegrityError as exc:
            # A concurrent ingest of the same audio won; the stored file is the same bytes.
            existing = await self._by_sha(sha256)
            if existing is not None:
                return self._duplicate(existing, viewer)
            raise MusicError(
                "duplicate_provider_track", "this provider track is already in the library", 409
            ) from exc
        return track, True

    # --- reading ---

    async def list(self, filters: TrackFilters, viewer: Viewer) -> tuple[list[MusicTrack], int]:
        conds: list[ColumnElement[bool]] = [visible_clause(viewer)]
        status = filters.status or "ready"
        if viewer.is_admin:
            if status != "all":
                conds.append(MusicTrack.status == status)
        else:
            conds.append(MusicTrack.status == status)
            if status != "ready":  # a client may follow its own pending or rejected uploads
                conds.append(
                    MusicTrack.owner_client_id == viewer.client_id
                    if viewer.client_id is not None
                    else false()
                )
        if filters.q:
            pat = _like(filters.q.strip())
            conds.append(
                or_(
                    MusicTrack.title.ilike(pat, escape="\\"),
                    MusicTrack.artist.ilike(pat, escape="\\"),
                    MusicTrack.genre.ilike(pat, escape="\\"),
                )
            )
        if filters.provider:
            conds.append(MusicTrack.provider == filters.provider)
        if filters.category:
            conds.append(MusicTrack.categories.contains([filters.category]))
        if filters.mood:
            conds.append(MusicTrack.moods.contains([filters.mood.strip().lower()]))
        if filters.genre:
            conds.append(func.lower(MusicTrack.genre) == filters.genre.strip().lower())
        if filters.instrumental is not None:
            conds.append(MusicTrack.instrumental.is_(filters.instrumental))
        if filters.commercial_only:
            conds.append(_commercial_clause(_now()))
        if filters.min_duration_s is not None:
            conds.append(MusicTrack.duration_ms >= int(filters.min_duration_s * 1000))
        if filters.max_duration_s is not None:
            conds.append(MusicTrack.duration_ms <= int(filters.max_duration_s * 1000))
        if filters.min_bpm is not None:
            conds.append(MusicTrack.bpm >= filters.min_bpm)
        if filters.max_bpm is not None:
            conds.append(MusicTrack.bpm <= filters.max_bpm)
        if filters.min_energy is not None:
            conds.append(MusicTrack.energy >= filters.min_energy)
        if filters.max_energy is not None:
            conds.append(MusicTrack.energy <= filters.max_energy)

        where = and_(*conds)
        total = int(
            await self.db.scalar(select(func.count()).select_from(MusicTrack).where(where)) or 0
        )

        stmt: Select[tuple[MusicTrack]] = select(MusicTrack).where(where)
        desc = filters.order == "desc"
        sort_col: Any
        if filters.sort == "usage":
            usage_q = select(MusicTrackUsage.track_id, func.count().label("n")).group_by(
                MusicTrackUsage.track_id
            )
            if not viewer.is_admin:  # a client ranks by its own usage only
                usage_q = usage_q.where(
                    MusicTrackUsage.client_id == viewer.client_id
                    if viewer.client_id is not None
                    else false()
                )
            usage = usage_q.subquery()
            stmt = stmt.outerjoin(usage, usage.c.track_id == MusicTrack.id)
            sort_col = func.coalesce(usage.c.n, 0)
        else:
            sort_col = {
                "created": MusicTrack.created_at,
                "title": func.lower(MusicTrack.title),
                "duration": MusicTrack.duration_ms,
                "bpm": MusicTrack.bpm,
                "energy": MusicTrack.energy,
            }[filters.sort]
        order = sort_col.desc().nulls_last() if desc else sort_col.asc().nulls_last()
        tie = MusicTrack.id.desc() if desc else MusicTrack.id.asc()
        page_size = max(1, min(int(filters.page_size), MAX_PAGE_SIZE))
        page = max(1, int(filters.page))
        stmt = stmt.order_by(order, tie).offset((page - 1) * page_size).limit(page_size)
        rows = list((await self.db.scalars(stmt)).all())
        return rows, total

    async def get(self, track_id: uuid.UUID, viewer: Viewer) -> MusicTrack | None:
        """The track if the viewer may see it; None otherwise (routes answer 404)."""
        track = await self.db.scalar(
            select(MusicTrack).where(MusicTrack.id == track_id, visible_clause(viewer))
        )
        if track is None:
            return None
        # Non-owners see only finished, usable tracks (as in list()): a shared track that is
        # still pending, was rejected by validation or is archived reads as not found.
        if track.status != "ready" and not (viewer.is_admin or _owns(track, viewer)):
            return None
        return track

    # --- writing ---

    async def update(self, track: MusicTrack, patch: TrackUpdateIn, viewer: Viewer) -> MusicTrack:
        changes = patch.model_dump(exclude_unset=True)
        if not viewer.is_admin:
            if not _owns(track, viewer):
                raise MusicError("not_owner", "only the owning client can edit this track", 403)
            if "status" in changes:
                raise MusicError("status_requires_admin", "only an administrator sets status", 403)
            if changes.get("visibility") == "shared":
                raise MusicError(
                    "shared_requires_admin", "only an administrator can share a track", 403
                )
            if track.visibility == "shared" and changes.get("licence_status") == "allowed":
                raise MusicError(
                    "licence_requires_admin",
                    "only an administrator can clear a shared track's licence",
                    403,
                )
        if changes.get("visibility") == "private" and track.owner_client_id is None:
            raise MusicError(
                "private_requires_client", "a private track needs an owning client", 422
            )
        for key in ("title", "artist", "licence_name"):
            if key in changes and changes[key] is None:
                raise MusicError("invalid_update", f"{key} cannot be empty", 422)

        evidence: dict[str, Any] | None = None
        if "licence_evidence" in changes:
            new = patch.licence_evidence
            evidence = new.model_dump(mode="json", exclude_none=True) if new is not None else {}
            # Rights confirmation was recorded at ingest; an evidence edit does not drop it.
            kept = (track.licence_evidence or {}).get("rights_confirmed_by")
            if kept and not evidence.get("rights_confirmed_by"):
                evidence["rights_confirmed_by"] = kept

        licence_keys = {"licence_status", "licence_evidence", "commercial_use"}
        if licence_keys & changes.keys():
            status = changes.get("licence_status") or track.licence_status
            commercial = changes.get("commercial_use")
            problems = providers.licence_record_problems(
                status,
                evidence if evidence is not None else track.licence_evidence,
                bool(track.commercial_use if commercial is None else commercial),
            )
            if problems:
                raise MusicError("invalid_licence", "; ".join(problems), 422)

        for key, value in changes.items():
            if key == "licence_evidence":
                track.licence_evidence = evidence or {}
            elif key == "bpm":
                track.bpm = _dec(value, "0.01")
            elif key == "energy":
                track.energy = _dec(value, "0.001")
            elif key in {"commercial_use", "attribution_required"}:
                if value is not None:
                    setattr(track, key, bool(value))
            elif key in {"moods", "categories", "tags"}:
                setattr(track, key, list(value or []))
            elif key == "status":
                if value is not None:
                    track.status = value
                    track.status_reason = None
            elif key == "visibility":
                if value is not None:
                    track.visibility = value
            elif key == "licence_status":
                if value is not None:
                    track.licence_status = value
            else:
                setattr(track, key, value)
        track.updated_at = _now()
        await self.db.flush()
        return track

    async def archive(self, track: MusicTrack, viewer: Viewer, *, purge: bool = False) -> None:
        """Archive (hidden, files kept), or with purge (admin only) delete the row and its
        master and preview files."""
        if purge and not viewer.is_admin:
            raise MusicError("purge_requires_admin", "only an administrator can purge files", 403)
        if not viewer.is_admin and not _owns(track, viewer):
            raise MusicError("not_owner", "only the owning client can archive this track", 403)
        if not purge:
            track.status = "archived"
            track.updated_at = _now()
            await self.db.flush()
            return

        active = await self.db.scalar(
            select(func.count())
            .select_from(MusicRenderJob)
            .where(
                MusicRenderJob.track_id == track.id,
                MusicRenderJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
        if active:
            raise MusicError("track_in_use", "a queued or running render job uses this track", 409)
        files: list[Path] = []
        master = storage.resolve_under(
            self.settings, track.storage_path, storage.library_dir(self.settings)
        )
        if master is not None:
            files.append(master)
        if track.preview_path:
            preview = storage.resolve_under(
                self.settings, track.preview_path, storage.previews_dir(self.settings)
            )
            if preview is not None:
                files.append(preview)
        await self.db.execute(delete(MusicTrack).where(MusicTrack.id == track.id))
        await self.db.flush()
        for f in files:
            await asyncio.to_thread(_unlink, f)

    # --- usage ---

    async def record_usage(
        self,
        track_id: uuid.UUID,
        client_id: uuid.UUID | None,
        context: str,
        *,
        job_id: uuid.UUID | None = None,
        external_ref: str | None = None,
    ) -> None:
        if context not in USAGE_CONTEXTS:
            raise MusicError("invalid_usage_context", f"unknown usage context {context!r}", 422)
        self.db.add(
            MusicTrackUsage(
                track_id=track_id,
                client_id=client_id,
                job_id=job_id,
                context=context,
                external_ref=external_ref,
                used_at=_now(),
            )
        )
        await self.db.flush()

    async def usage_summary(
        self, track_ids: Iterable[uuid.UUID], client_id: uuid.UUID | None = None
    ) -> dict[uuid.UUID, tuple[int, datetime | None]]:
        ids = list(dict.fromkeys(track_ids))
        if not ids:
            return {}
        stmt = (
            select(MusicTrackUsage.track_id, func.count(), func.max(MusicTrackUsage.used_at))
            .where(MusicTrackUsage.track_id.in_(ids))
            .group_by(MusicTrackUsage.track_id)
        )
        if client_id is not None:
            stmt = stmt.where(MusicTrackUsage.client_id == client_id)
        out: dict[uuid.UUID, tuple[int, datetime | None]] = {i: (0, None) for i in ids}
        for tid, n, last in (await self.db.execute(stmt)).all():
            out[tid] = (int(n), last)
        return out

    async def recent_track_ids(self, client_id: uuid.UUID, days: int) -> set[uuid.UUID]:
        if days <= 0:
            return set()
        since = _now() - timedelta(days=days)
        rows = await self.db.scalars(
            select(MusicTrackUsage.track_id)
            .where(MusicTrackUsage.client_id == client_id, MusicTrackUsage.used_at >= since)
            .distinct()
        )
        return set(rows.all())

    # --- counts ---

    async def category_counts(self, viewer: Viewer) -> dict[str, int]:
        """Ready tracks the viewer can see, per category (every known category listed)."""
        cat = func.jsonb_array_elements_text(MusicTrack.categories).table_valued("value")
        stmt = (
            select(cat.c.value, func.count())
            .select_from(MusicTrack)
            .join(cat, true())
            .where(MusicTrack.status == "ready", visible_clause(viewer))
            .group_by(cat.c.value)
        )
        out = dict.fromkeys(CATEGORIES, 0)
        for name, n in (await self.db.execute(stmt)).all():
            out[str(name)] = int(n)
        return out

    async def stats(self, viewer: Viewer) -> dict[str, Any]:
        """{"tracks": ..., "usage": ...}: the client's view, or global for an admin."""
        vis = visible_clause(viewer)
        by_status = {
            str(s): int(n)
            for s, n in (
                await self.db.execute(
                    select(MusicTrack.status, func.count()).where(vis).group_by(MusicTrack.status)
                )
            ).all()
        }
        by_provider = {
            str(p): int(n)
            for p, n in (
                await self.db.execute(
                    select(MusicTrack.provider, func.count())
                    .where(vis, MusicTrack.status == "ready")
                    .group_by(MusicTrack.provider)
                )
            ).all()
        }
        tracks: dict[str, Any] = {
            "ready": by_status.get("ready", 0),
            "by_provider": by_provider,
            "by_category": await self.category_counts(viewer),
        }
        if viewer.is_admin:
            tracks["by_status"] = by_status
            tracks["total"] = sum(by_status.values())
        else:
            own = await self.db.scalar(
                select(func.count())
                .select_from(MusicTrack)
                .where(
                    MusicTrack.owner_client_id == viewer.client_id
                    if viewer.client_id is not None
                    else false()
                )
            )
            tracks["own_private"] = int(own or 0)

        since = _now() - timedelta(days=30)
        uconds: list[ColumnElement[bool]] = [MusicTrackUsage.used_at >= since]
        if not viewer.is_admin:
            uconds.append(
                MusicTrackUsage.client_id == viewer.client_id
                if viewer.client_id is not None
                else false()
            )
        by_context = {
            str(c): int(n)
            for c, n in (
                await self.db.execute(
                    select(MusicTrackUsage.context, func.count())
                    .where(*uconds)
                    .group_by(MusicTrackUsage.context)
                )
            ).all()
        }
        n_col = func.count().label("n")
        top_rows = (
            await self.db.execute(
                select(MusicTrackUsage.track_id, MusicTrack.title, n_col)
                .join(MusicTrack, MusicTrack.id == MusicTrackUsage.track_id)
                .where(*uconds)
                .group_by(MusicTrackUsage.track_id, MusicTrack.title)
                .order_by(n_col.desc(), MusicTrackUsage.track_id)
                .limit(10)
            )
        ).all()
        usage = {
            "days": 30,
            "total": sum(by_context.values()),
            "by_context": by_context,
            "top_tracks": [
                {"track_id": str(tid), "title": title, "count": int(n)}
                for tid, title, n in top_rows
            ],
        }
        return {"tracks": tracks, "usage": usage}


def remove_staged(path: Path) -> None:
    """Remove a staged file a caller decided not to ingest (missing is fine)."""
    _unlink(path)


__all__ = ["LibraryService", "remove_staged", "track_out", "visible_clause"]
