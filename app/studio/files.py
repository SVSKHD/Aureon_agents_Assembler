"""Files on the HDD: mount checks, symlink-safe opening, hashing, streaming and atomic writes.

- Nothing is read or written unless the data disk is really mounted: its marker file exists and
  the Studio directory is on the same filesystem. An unmounted disk would otherwise fill the SSD.
- Paths are opened component by component with O_NOFOLLOW from a directory handle, so no part of
  a path can be swapped for a symlink between a check and its use. Hard links are refused.
- A file is hashed when it is imported, approved and sent. For viewing, the open handle's size,
  mtime and inode must equal those of the hashed file; seeking never re-reads the whole file.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import stat
import time
import uuid
from collections.abc import AsyncIterator, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path

import anyio
from starlette.responses import Response, StreamingResponse

from app.core.config import Settings
from app.models.studio import StudioAsset
from app.music.streaming import parse_range
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings

GIB = 1024**3
READ_CHUNK = 1024 * 1024
STREAM_CHUNK = 256 * 1024
MEDIA_TYPES = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
    ".aac": "audio/aac", ".json": "application/json", ".txt": "text/plain", ".srt": "text/plain",
    ".glb": "model/gltf-binary", ".blend": "application/x-blender", ".py": "application/x-python",
}  # fmt: skip
AREAS = ("projects", "renders", "generated", "cache", "temp", "archive", "library")


@dataclass(frozen=True, slots=True)
class Identity:
    size: int
    mtime_ns: int
    inode: int

    @classmethod
    def of(cls, st: os.stat_result) -> Identity:
        return cls(st.st_size, st.st_mtime_ns, st.st_ino)


@dataclass(frozen=True, slots=True)
class Hashed:
    sha256: str
    identity: Identity


class StudioFiles:
    """The Studio directory of one process. Methods that read whole files block: call them
    with anyio.to_thread, and never inside a database transaction."""

    def __init__(self, settings: Settings, studio: StudioSettings) -> None:
        self.data_root = settings.DATA_ROOT
        self.marker = settings.data_marker_path
        self.root = settings.DATA_ROOT / studio.STUDIO_DIR
        self.min_free = int(studio.STUDIO_MIN_FREE_GB * GIB)
        self.import_max = int(studio.STUDIO_IMPORT_MAX_GB * GIB)
        self.upload_max = int(studio.STUDIO_UPLOAD_MAX_GB * GIB)
        self.piece_bytes = studio.STUDIO_UPLOAD_PIECE_MB * 1024 * 1024
        self.upload_parallel = studio.STUDIO_UPLOAD_PARALLEL
        self.cache_max = int(studio.STUDIO_CACHE_MAX_GB * GIB)

    # --- the disk -------------------------------------------------------------------------

    def require_mount(self) -> None:
        try:
            ok = self.marker.is_file() and self.root.is_dir() and not self.root.is_symlink()
            ok = ok and self.root.stat().st_dev == self.marker.stat().st_dev
        except OSError:
            ok = False
        if not ok:
            raise StudioError(503, "storage_unavailable", "The Studio media disk is not available.")

    def require_space(self, incoming: int = 0) -> None:
        self.require_mount()
        if shutil.disk_usage(self.root).free - incoming < self.min_free:
            raise StudioError(
                507, "storage_low", "The media disk is below its free-space limit; nothing written."
            )

    # --- opening --------------------------------------------------------------------------

    @staticmethod
    def _parts(relative: str) -> list[str]:
        parts = relative.split("/")
        if (
            not relative
            or "\\" in relative
            or "\x00" in relative
            or any(p in ("", ".", "..") for p in parts)
        ):
            raise StudioError(422, "invalid_path", "A relative path without traversal is required.")
        return parts

    @contextlib.contextmanager
    def _dir(self, parts: list[str], *, create: bool = False) -> Iterator[int]:
        self.require_mount()
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts:
                if create:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, 0o750, dir_fd=fd)
                try:
                    nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError:
                    raise StudioError(404, "file_not_found", "File or folder not found.") from None
                os.close(fd)
                fd = nxt
            yield fd
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def open(self, relative: str) -> Iterator[int]:
        """A read-only descriptor of a regular file below the Studio directory."""
        *dirs, name = self._parts(relative)
        with self._dir(dirs) as dfd:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except OSError:
                raise StudioError(404, "file_not_found", "File or folder not found.") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise StudioError(422, "invalid_file", "Only regular files are accepted.")
            if st.st_nlink != 1:
                raise StudioError(422, "hard_link", "Hard-linked files are not accepted.")
            yield fd
        finally:
            os.close(fd)

    def read(self, relative: str, limit: int) -> bytes:
        with self.open(relative) as fd:
            if os.fstat(fd).st_size > limit:
                raise StudioError(413, "file_too_large", "The file exceeds the size limit.")
            out = bytearray()
            while len(out) <= limit and (chunk := os.read(fd, READ_CHUNK)):
                out += chunk
            if len(out) > limit:
                raise StudioError(413, "file_too_large", "The file exceeds the size limit.")
            return bytes(out)

    def exists_dir(self, relative: str) -> None:
        with self._dir(self._parts(relative)):
            pass

    def path(self, relative: str) -> Path:
        """An absolute path for a tool such as FFmpeg, after the same checks."""
        with self.open(relative):
            return self.root / relative

    # --- hashing --------------------------------------------------------------------------

    @staticmethod
    def hash_fd(fd: int) -> Hashed:
        before = Identity.of(os.fstat(fd))
        h = hashlib.sha256()
        offset = 0
        while chunk := os.pread(fd, READ_CHUNK, offset):
            h.update(chunk)
            offset += len(chunk)
        if Identity.of(os.fstat(fd)) != before or offset != before.size:
            raise StudioError(409, "asset_changed", "A file changed while it was being read.")
        return Hashed(h.hexdigest(), before)

    def hash(self, relative: str) -> Hashed:
        with self.open(relative) as fd:
            return self.hash_fd(fd)

    def hash_file(self, path: Path) -> str:
        """The fingerprint of a file in a work directory."""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            return self.hash_fd(fd).sha256
        finally:
            os.close(fd)

    def verify(self, asset: StudioAsset) -> Identity:
        """Re-read the whole file and compare it with the registration."""
        require_available(asset)
        found = self.hash(asset.path)
        if found.sha256 != asset.sha256:
            raise StudioError(409, "asset_changed", f"Asset {asset.id} is not the registered file.")
        return found.identity

    def read_part(self, asset: StudioAsset, offset: int, length: int) -> bytes:
        """A part of a file that is still the one that was hashed."""
        require_available(asset)
        with self.open(asset.path) as fd:
            if Identity.of(os.fstat(fd)) != Identity(asset.bytes, asset.mtime_ns, asset.inode):
                raise StudioError(409, "asset_changed", f"Asset {asset.id} changed on disk.")
            out = bytearray()
            while len(out) < length and (
                chunk := os.pread(fd, min(READ_CHUNK, length - len(out)), offset + len(out))
            ):
                out += chunk
        if len(out) != length:
            raise StudioError(409, "asset_changed", f"Asset {asset.id} is shorter than expected.")
        return bytes(out)

    # --- writing --------------------------------------------------------------------------

    def temp_dir(self) -> Path:
        """A private work directory on the HDD. The caller removes it."""
        self.require_space()
        name = f"work-{uuid.uuid4().hex}"
        with self._dir(["temp"], create=True) as dfd:
            os.mkdir(name, 0o700, dir_fd=dfd)
        return self.root / "temp" / name

    def adopt(self, source: Path, relative: str) -> Hashed:
        """Move a finished file from a work directory to its final place, once. An existing
        identical file is kept (the same content was produced before)."""
        *dirs, name = self._parts(relative)
        with self._dir(dirs, create=True) as dfd:
            src = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                new = self.hash_fd(src)
                os.fsync(src)
            finally:
                os.close(src)
            try:
                os.link(source, name, dst_dir_fd=dfd, follow_symlinks=False)
            except FileExistsError:
                os.unlink(source)
                old = self.hash(relative)
                if old.sha256 != new.sha256:
                    raise StudioError(
                        409, "file_exists", "Another file already has this name."
                    ) from None
                return old
            os.unlink(source)
            os.fsync(dfd)
        return new

    def present(self, asset: StudioAsset) -> bool:
        """Is the registered file still there, unchanged? Reads no content."""
        if asset.purged_at is not None or asset.quarantined_at is not None:
            return False
        return self.identity(asset.path) == Identity(asset.bytes, asset.mtime_ns, asset.inode)

    # --- moving registered files ----------------------------------------------------------

    def identity(self, relative: str) -> Identity | None:
        """What the file at this path is, without reading it; None when there is none."""
        try:
            with self.open(relative) as fd:
                return Identity.of(os.fstat(fd))
        except StudioError as exc:
            if exc.status >= 500:  # the disk is gone, not the file
                raise
            return None

    def move(self, source: str, target: str) -> None:
        """Rename within the disk. The caller is the only one who moves files (one job at a
        time); an existing target is refused."""
        *from_dirs, name = self._parts(source)
        *to_dirs, new = self._parts(target)
        with self._dir(from_dirs) as src, self._dir(to_dirs, create=True) as dst:
            try:
                os.lstat(new, dir_fd=dst)
            except FileNotFoundError:
                pass
            else:
                raise StudioError(409, "file_exists", "Another file already has this name.")
            os.rename(name, new, src_dir_fd=src, dst_dir_fd=dst)
            os.fsync(dst)
            os.fsync(src)

    def remove(self, relative: str) -> None:
        *dirs, name = self._parts(relative)
        with self._dir(dirs) as dfd, contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=dfd)

    def old_files(self, relative: str, days: int) -> list[tuple[str, int]]:
        """(path, size) of every regular file below that has not changed for `days`."""
        self.require_mount()
        out, limit = [], time.time() - days * 86400
        for folder, _, names in os.walk(self.root / relative, followlinks=False):
            for name in names:
                path = Path(folder) / name
                with contextlib.suppress(OSError):
                    st = path.lstat()
                    if stat.S_ISREG(st.st_mode) and st.st_mtime < limit:
                        out.append((path.relative_to(self.root).as_posix(), st.st_size))
        return out

    # --- rendered pieces ------------------------------------------------------------------

    @staticmethod
    def _piece(brand: str, key: str, suffix: str) -> str:
        return f"cache/{brand}/{key[:2]}/{key}{suffix}"

    def cached(self, brand: str, key: str, suffix: str = ".mp4") -> Path | None:
        """A finished piece, marked as used now."""
        self.require_mount()
        path = self.root / self._piece(brand, key, suffix)
        try:
            os.utime(path, follow_symlinks=False)
        except OSError:
            return None
        return path

    def cache(self, source: Path, brand: str, key: str, suffix: str = ".mp4") -> Path:
        """Keep a finished piece under its key. It appears complete or not at all."""
        *dirs, name = self._parts(self._piece(brand, key, suffix))
        with self._dir(dirs, create=True) as dfd:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(source, name, dst_dir_fd=dfd)
        return self.root / self._piece(brand, key, suffix)

    def piece(self, brand: str, key: str, suffix: str) -> bytes:
        """A small finished piece as a whole."""
        with self.open(self._piece(brand, key, suffix)) as fd:
            return b"".join(iter(lambda: os.read(fd, READ_CHUNK), b""))

    def trim_cache(self, keep: Collection[str] = ()) -> int:
        """Delete the least recently used pieces above the limit. Returns the bytes freed."""
        self.require_mount()
        found = []
        for path in (self.root / "cache").glob("*/??/*"):
            with contextlib.suppress(OSError):
                st = path.lstat()
                if stat.S_ISREG(st.st_mode):
                    found.append((st.st_mtime, st.st_size, path))
        total, freed = sum(f[1] for f in found), 0
        for _, size, path in sorted(found):
            if total - freed <= self.cache_max:
                break
            if path.stem not in keep:
                path.unlink(missing_ok=True)
                freed += size
        return freed

    def clean_temp(self, older_than_s: int = 2 * 86400) -> int:
        """Remove work directories and uploads that a crash or a closed browser left behind."""
        self.require_mount()
        n = 0
        for path in (self.root / "temp").glob("*"):
            if not path.name.startswith(("work-", "upload-")) or path.is_symlink():
                continue
            try:
                newest = max([path.stat().st_mtime, *(p.lstat().st_mtime for p in path.glob("*"))])
                if time.time() - newest < older_than_s:
                    continue
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                n += 1
            except OSError:
                continue
        return n

    # --- serving --------------------------------------------------------------------------

    def serve(self, asset: StudioAsset, range_header: str | None, if_range: str | None) -> Response:
        require_available(asset)
        with self.open(asset.path) as fd:
            st = os.fstat(fd)
            if Identity.of(st) != Identity(asset.bytes, asset.mtime_ns, asset.inode):
                raise StudioError(
                    409, "asset_changed", "The file on disk is not the registered one."
                )
            fd = os.dup(fd)
        name = f"{asset.id}{Path(asset.path).suffix}".replace(":", "_")
        return stream(
            fd, st.st_size, f'"{asset.sha256}"', name, asset.media_type, range_header, if_range
        )


def stream(
    fd: int, size: int, etag: str, name: str, media_type: str,
    range_header: str | None, if_range: str | None,
) -> Response:  # fmt: skip
    """The open file, or the part that was asked for. Closes `fd`."""
    headers = {
        "Accept-Ranges": "bytes",
        # Otherwise nginx spools a large video to its temp files on the SSD.
        "X-Accel-Buffering": "no",
        "ETag": etag,
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Content-Disposition": f'inline; filename="{name}"',
    }
    wanted = range_header if if_range is None or if_range.strip() == etag else None
    start, end, status = 0, size - 1, 200
    if wanted:
        try:
            rng = parse_range(wanted, size)
        except ValueError:  # more digits than Python reads
            rng = None
        if rng is None:
            os.close(fd)
            return Response(
                status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"}
            )
        (start, end), status = rng, 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    return FdResponse(fd, start, end - start + 1, status, media_type, headers)


def open_below(root: Path, relative: str) -> int:
    """A read-only descriptor of a regular file below `root`, no part of the path being a link."""
    *dirs, name = StudioFiles._parts(relative)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in dirs:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        raise OSError("not a regular file")
    return file


async def _chunks(fd: int, offset: int, left: int) -> AsyncIterator[bytes]:
    while left > 0:
        chunk = await anyio.to_thread.run_sync(os.pread, fd, min(STREAM_CHUNK, left), offset)
        if not chunk:
            return
        offset += len(chunk)
        left -= len(chunk)
        yield chunk


class FdResponse(StreamingResponse):
    """Streams part of an open descriptor and always closes it, also when never iterated."""

    def __init__(
        self,
        fd: int,
        start: int,
        length: int,
        status: int,
        media_type: str,
        headers: dict[str, str],
    ) -> None:
        self._fd: int | None = fd
        super().__init__(
            _chunks(fd, start, length),
            status_code=status,
            media_type=media_type,
            headers=headers,
        )

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.close()

    def __del__(self) -> None:
        self.close()


def require_available(asset: StudioAsset) -> None:
    if asset.purged_at is not None:
        raise StudioError(410, "asset_purged", "This file was removed by retention.")
    if asset.quarantined_at is not None:
        raise StudioError(409, "asset_archived", "This file is archived; restore it first.")


def media_type_for(path: str) -> str:
    return MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def write_new(path: Path, data: bytes) -> None:
    """Create a private file that must not exist yet."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
