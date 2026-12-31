"""Studio documents and files without a database (docs/54-studio.md)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import numpy as np
import pytest

from app.core.config import Settings
from app.models.studio import StudioAsset
from app.studio import documents, importer, overview
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettings
from tests.studio_helpers import BRAND, STUDIO, make_folder, studio_root, timeline_v4


@pytest.fixture
def files(settings: Settings) -> StudioFiles:
    studio_root(settings)
    return StudioFiles(settings, STUDIO)


def code(exc: pytest.ExceptionInfo[StudioError]) -> str:
    return exc.value.code


# --- documents -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"[" * 200_000, "invalid_json"),
        (b"[" * 100 + b"]" * 100, "json_too_deep"),
        (b'{"a": NaN}', "invalid_json"),
        (b'{"a": 1e999}', "invalid_json"),
        (b'{"a": "\\u0000"}', "invalid_text"),
        (b"\xff", "invalid_json"),
    ],
)
def test_hostile_json_is_refused_with_a_reason(raw: bytes, expected: str) -> None:
    with pytest.raises(StudioError) as exc:
        documents.parse_json(raw)
    assert code(exc) == expected


def test_a_10000_clip_parent_chain_validates_quickly() -> None:
    t = timeline_v4(clips=10_000)
    for i, c in enumerate(t["clips"][1:]):
        c["parentId"] = f"c{i}"
    start = time.monotonic()
    assert documents.validate_timeline(t, BRAND, "reel-1", set()) == "schema4_structural"
    assert time.monotonic() - start < 5  # the reference needed about 15 s
    t["clips"][0]["parentId"] = "c9999"
    with pytest.raises(StudioError, match="circular"):
        documents.validate_timeline(t, BRAND, "reel-1", set())


def test_timeline_must_match_brand_project_and_assets() -> None:
    with pytest.raises(StudioError) as exc:
        documents.validate_timeline(timeline_v4(brand="svskhd"), BRAND, "reel-1", set())
    assert code(exc) == "identity_mismatch"
    t = timeline_v4()
    t["clips"][0]["assetId"] = "nope"
    with pytest.raises(StudioError) as exc:
        documents.validate_timeline(t, BRAND, "reel-1", {"video"})
    assert code(exc) == "missing_asset"


def test_a_wrong_word_is_answered_with_the_allowed_ones() -> None:
    t = timeline_v4()
    t["schema"] = 5
    t["kind"] = "secret-word"
    with pytest.raises(StudioError) as exc:
        documents.validate_timeline(t, BRAND, "reel-1", {"video"})
    said = str(exc.value.message)
    assert "at 'kind'" in said and "Allowed: video, image, audio." in said
    # what somebody wrote is not repeated
    assert "secret-word" not in said


# --- the disk -------------------------------------------------------------------------------


def test_nothing_is_touched_without_the_mounted_disk(files: StudioFiles) -> None:
    files.marker.unlink()
    for call in (files.temp_dir, files.require_space, lambda: files.hash("projects/x")):
        with pytest.raises(StudioError) as exc:
            call()
        assert code(exc) == "storage_unavailable"
    assert not (files.root / "temp").exists()


def test_low_space_refuses_writes(settings: Settings) -> None:
    studio_root(settings)
    full = StudioFiles(settings, StudioSettings(STUDIO_MIN_FREE_GB=10**9))
    with pytest.raises(StudioError) as exc:
        full.temp_dir()
    assert code(exc) == "storage_low"


@pytest.mark.parametrize("bad", ["../x", "/etc/passwd", "a//b", "a/./b", "", "a\\b", "a\x00"])
def test_traversal_is_refused(files: StudioFiles, bad: str) -> None:
    with pytest.raises(StudioError) as exc:
        files.hash(bad)
    assert code(exc) == "invalid_path"


def test_symlinks_hard_links_and_special_files_are_refused(
    files: StudioFiles, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("x")
    d = files.root / "projects"
    d.mkdir()
    (d / "link").symlink_to(secret)
    (d / "dir").symlink_to(tmp_path, target_is_directory=True)
    (d / "one").write_text("x")
    os.link(d / "one", d / "two")
    os.mkfifo(d / "pipe")
    for rel in ("projects/link", "projects/dir/secret", "projects/two", "projects/pipe"):
        with pytest.raises(StudioError):
            files.hash(rel)


def test_adopt_is_atomic_and_never_replaces_other_content(files: StudioFiles) -> None:
    for content, expected in ((b"one", None), (b"one", None), (b"two", "file_exists")):
        src = files.temp_dir() / "out"
        src.write_bytes(content)
        if expected is None:
            files.adopt(src, "renders/a/out.mp4")
        else:
            with pytest.raises(StudioError) as exc:
                files.adopt(src, "renders/a/out.mp4")
            assert code(exc) == expected
        assert not src.exists()
    assert (files.root / "renders/a/out.mp4").read_bytes() == b"one"


# --- import ---------------------------------------------------------------------------------


def test_import_limit_is_checked_before_hashing(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_folder(settings)
    small = StudioFiles(settings, StudioSettings(STUDIO_IMPORT_MAX_GB=1e-9))
    monkeypatch.setattr(small, "hash", lambda _: pytest.fail("hashed an oversized import"))
    with pytest.raises(StudioError) as exc:
        importer.inspect(small, BRAND, "reel-1")
    assert code(exc) == "import_too_large"


def test_checksum_and_brand_must_match(settings: Settings, files: StudioFiles) -> None:
    make_folder(settings, brand_id="svskhd")
    with pytest.raises(StudioError) as exc:
        importer.inspect(files, BRAND, "reel-1")
    assert code(exc) == "identity_mismatch"
    asset = {"id": "v", "path": "reel.mp4", "role": "original_video", "sha256": "0" * 64}
    make_folder(settings, folder="reel-2", assets=[asset])
    with pytest.raises(StudioError) as exc:
        importer.inspect(files, BRAND, "reel-2")
    assert code(exc) == "checksum_mismatch"


def test_serving_never_hashes_and_notices_a_changed_file(
    files: StudioFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = files.root / "v.mp4"
    p.write_bytes(b"0123456789")
    h = files.hash("v.mp4")
    asset = StudioAsset(
        id="v", path="v.mp4", media_type="video/mp4", sha256=h.sha256, bytes=10,
        mtime_ns=h.identity.mtime_ns, inode=h.identity.inode,
    )  # fmt: skip
    monkeypatch.setattr(StudioFiles, "hash_fd", lambda *_: pytest.fail("hashed while serving"))
    before = len(os.listdir("/proc/self/fd"))
    for rng, status, length in (
        (None, 200, "10"), ("bytes=2-3", 206, "2"), ("bytes=-1", 206, "1"), ("bytes=99-", 416, "0"),
    ):  # fmt: skip
        r = files.serve(asset, rng, None)
        assert (r.status_code, r.headers["content-length"]) == (status, length)
        del r
    assert files.serve(asset, "bytes=0-0", '"stale"').status_code == 200
    assert len(os.listdir("/proc/self/fd")) == before  # no descriptor leaks
    p.write_bytes(b"0123456780")
    os.utime(p, ns=(0, h.identity.mtime_ns + 1))  # the disk's clock may not have moved yet
    with pytest.raises(StudioError) as exc:
        files.serve(asset, None, None)
    assert code(exc) == "asset_changed"


def test_loudness_is_the_loudest_sample_of_every_10_ms(tmp_path: Path) -> None:
    step = overview.RATE // overview.POINTS_PER_SECOND
    pcm = np.zeros(step * 5 // 2, "<i2")
    pcm[3], pcm[step + 1], pcm[-1] = 32767, -32768, 1280
    (tmp_path / "a.pcm").write_bytes(pcm.tobytes())
    assert list(overview.peaks(tmp_path / "a.pcm", 4)) == [255, 255, 10, 0]
    (tmp_path / "b.pcm").write_bytes(b"")
    assert overview.peaks(tmp_path / "b.pcm", 3) == b"\0\0\0"
