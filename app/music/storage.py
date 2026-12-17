"""Every path under DATA_ROOT/music. Paths are built from SHA-256 hex digests and UUIDs only:
no client-supplied text ever reaches the filesystem.

    DATA_ROOT/music/library/<sha[:2]>/<sha>.<ext>   permanent masters (never cleaned up)
    DATA_ROOT/music/previews/<track_id>.mp3          permanent previews (rebuildable)
    DATA_ROOT/music/inbox/                           admin-managed import drop folder
    DATA_ROOT/music/staging/<uuid>                   uploads in flight (temporary)
    DATA_ROOT/music/renders/<job_id>/                render work dirs and outputs (temporary)

Cleanup (app/music/cleanup.py) only ever deletes under `staging` and `renders`.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from app.core.config import Settings
from app.music.scopes import AUDIO_FORMATS

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
INBOX_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,199}$")


def music_root(settings: Settings) -> Path:
    return settings.DATA_ROOT / "music"


def library_dir(settings: Settings) -> Path:
    return music_root(settings) / "library"


def previews_dir(settings: Settings) -> Path:
    return music_root(settings) / "previews"


def inbox_dir(settings: Settings) -> Path:
    return music_root(settings) / "inbox"


def staging_dir(settings: Settings) -> Path:
    return music_root(settings) / "staging"


def renders_dir(settings: Settings) -> Path:
    return music_root(settings) / "renders"


# Areas cleanup may delete from; anything else is permanent.
def temporary_dirs(settings: Settings) -> tuple[Path, Path]:
    return staging_dir(settings), renders_dir(settings)


def ensure_dirs(settings: Settings) -> None:
    for d in (
        library_dir(settings),
        previews_dir(settings),
        inbox_dir(settings),
        staging_dir(settings),
        renders_dir(settings),
    ):
        d.mkdir(parents=True, exist_ok=True, mode=0o750)


def master_relpath(sha256: str, fmt: str) -> str:
    """music/library/<sha[:2]>/<sha>.<fmt>, relative to DATA_ROOT."""
    if not SHA_RE.match(sha256):
        raise ValueError("bad sha256")
    if fmt not in AUDIO_FORMATS:
        raise ValueError("bad audio format")
    return f"music/library/{sha256[:2]}/{sha256}.{fmt}"


def preview_relpath(track_id: uuid.UUID) -> str:
    return f"music/previews/{uuid.UUID(str(track_id))}.mp3"


def render_job_dir(settings: Settings, job_id: uuid.UUID) -> Path:
    return renders_dir(settings) / str(uuid.UUID(str(job_id)))


def render_output_relpath(job_id: uuid.UUID) -> str:
    return f"music/renders/{uuid.UUID(str(job_id))}/output.mp4"


def new_staging_path(settings: Settings) -> Path:
    return staging_dir(settings) / f"{uuid.uuid4()}.part"


def resolve_under(settings: Settings, relative: str, area: Path) -> Path | None:
    """DATA_ROOT/relative, only if it resolves inside `area` (symlinks resolved). None otherwise."""
    root = area.resolve()
    candidate = (settings.DATA_ROOT / relative).resolve()
    if not candidate.is_relative_to(root):
        return None
    return candidate


def inbox_file(settings: Settings, name: str) -> Path | None:
    """A file directly inside the inbox, by plain name. None for anything else."""
    if not INBOX_NAME_RE.match(name) or name in {".", ".."} or "/" in name or "\\" in name:
        return None
    root = inbox_dir(settings).resolve()
    candidate = (root / name).resolve()
    if candidate.parent != root or not candidate.is_file():
        return None
    return candidate
