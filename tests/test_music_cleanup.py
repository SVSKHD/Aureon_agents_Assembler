"""app/music/cleanup.py without a database: the delete guard, staging age cleanup, disk report."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

from app.core.config import Settings
from app.music import cleanup, storage
from app.music.contracts import MusicError


@pytest.fixture
def areas(settings: Settings) -> Settings:
    storage.ensure_dirs(settings)
    return settings


def _old(path: Path, seconds: float = 7200) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def _permanent_files(settings: Settings) -> list[Path]:
    sha = "ab" * 32
    master = settings.DATA_ROOT / storage.master_relpath(sha, "mp3")
    master.parent.mkdir(parents=True, exist_ok=True)
    master.write_bytes(b"master")
    preview = settings.DATA_ROOT / storage.preview_relpath(uuid.uuid4())
    preview.write_bytes(b"preview")
    inbox = storage.inbox_dir(settings) / "drop.mp3"
    inbox.write_bytes(b"inbox")
    for p in (master, preview, inbox):
        _old(p, 10 * 86400)
    return [master, preview, inbox]


def test_guard_refuses_permanent_and_outside_paths(areas: Settings, tmp_path: Path) -> None:
    s = areas
    master, preview, inbox = _permanent_files(s)
    refused = [
        master,
        master.parent,
        preview,
        inbox,
        storage.library_dir(s),
        storage.previews_dir(s),
        storage.music_root(s),
        s.DATA_ROOT,
        storage.staging_dir(s),  # the area itself
        storage.renders_dir(s),
        storage.renders_dir(s) / ".." / "library" / master.parent.name / master.name,
        storage.staging_dir(s) / ".." / "previews" / preview.name,
        tmp_path / "elsewhere.txt",
        Path("/etc/passwd"),
    ]
    for p in refused:
        with pytest.raises(MusicError) as ei:
            cleanup.ensure_temporary(s, p)
        assert ei.value.code == "unsafe_path", p
        assert cleanup.remove_temporary(s, p) is False, p
    for p in (master, preview, inbox):
        assert p.read_bytes()  # still there
    ok = storage.staging_dir(s) / "x.part"
    assert cleanup.ensure_temporary(s, ok) == ok.resolve()


def test_guard_follows_no_symlinks(areas: Settings) -> None:
    s = areas
    master, preview, _ = _permanent_files(s)
    # A link inside staging pointing at a master: the link goes, the master stays.
    link = storage.staging_dir(s) / "link.part"
    link.symlink_to(master)
    assert cleanup.remove_temporary(s, link) is True
    assert not link.is_symlink() and master.read_bytes() == b"master"
    # A render dir that is a symlink to the previews dir: removed as a link only.
    job_dir = storage.renders_dir(s) / str(uuid.uuid4())
    job_dir.symlink_to(storage.previews_dir(s), target_is_directory=True)
    assert cleanup.remove_temporary(s, job_dir) is True
    assert preview.read_bytes() == b"preview"
    # A path *through* a symlinked dir that lands in the library is refused.
    sneaky = storage.staging_dir(s) / "lib"
    sneaky.symlink_to(storage.library_dir(s), target_is_directory=True)
    inside = sneaky / master.parent.name / master.name
    assert cleanup.remove_temporary(s, inside) is False
    assert master.exists()


def test_guard_refuses_temporary_dir_pointing_at_library(areas: Settings) -> None:
    s = areas
    master, _, _ = _permanent_files(s)
    renders = storage.renders_dir(s)
    renders.rmdir()
    renders.symlink_to(storage.library_dir(s), target_is_directory=True)
    assert cleanup.remove_temporary(s, renders / master.parent.name) is False
    assert master.exists()


def test_staging_age_cleanup(areas: Settings) -> None:
    s = areas
    permanent = _permanent_files(s)
    staging = storage.staging_dir(s)
    fresh = staging / "fresh.part"
    fresh.write_bytes(b"1")
    stale = staging / "stale.part"
    stale.write_bytes(b"2")
    _old(stale)
    stale_dir = staging / "olddir"
    (stale_dir / "sub").mkdir(parents=True)
    (stale_dir / "sub" / "f").write_bytes(b"3")
    _old(stale_dir)
    assert cleanup.clean_staging(s) == 2
    assert fresh.exists() and not stale.exists() and not stale_dir.exists()
    assert all(p.exists() for p in permanent)


def test_dir_size_and_disk_report(areas: Settings) -> None:
    s = areas
    _permanent_files(s)
    (storage.renders_dir(s) / "r").mkdir()
    (storage.renders_dir(s) / "r" / "out.mp4").write_bytes(b"x" * 1000)
    (storage.staging_dir(s) / "a.part").write_bytes(b"y" * 10)
    # A symlink to a big file is not counted.
    (storage.staging_dir(s) / "link").symlink_to(storage.renders_dir(s) / "r" / "out.mp4")
    report = cleanup.disk_report(s)
    assert set(report) == {
        "total_bytes",
        "free_bytes",
        "used_bytes",
        "library_bytes",
        "previews_bytes",
        "renders_bytes",
        "staging_bytes",
        "inbox_bytes",
        "min_free_bytes",
        "render_cap_bytes",
        "ok",
    }
    assert report["renders_bytes"] == 1000 and report["staging_bytes"] == 10
    assert report["library_bytes"] == 6 and report["previews_bytes"] == 7
    assert report["inbox_bytes"] == 5
    assert report["total_bytes"] > 0 and report["min_free_bytes"] == 5 * 1024**3


def test_write_refusal(areas: Settings) -> None:
    s = areas.model_copy(update={"MUSIC_MIN_FREE_GB": 0.0, "MUSIC_RENDER_STORAGE_MAX_GB": 0.1})
    assert cleanup.write_refusal(s, for_render=True) is None
    huge = s.model_copy(update={"MUSIC_MIN_FREE_GB": 10_000_000.0})
    assert "MUSIC_MIN_FREE_GB" in (cleanup.write_refusal(huge, for_render=False) or "")
    big = storage.renders_dir(s) / "big"
    with big.open("wb") as f:
        f.truncate(int(0.1 * 1024**3) + 1)  # sparse; dir_size counts st_size
    assert cleanup.write_refusal(s, for_render=False) is None
    assert "MUSIC_RENDER_STORAGE_MAX_GB" in (cleanup.write_refusal(s, for_render=True) or "")
    assert cleanup.disk_report(s)["ok"] is False
