"""Studio's media tests skip where ffmpeg/ffprobe is missing; in CI that must never happen."""

from __future__ import annotations

import os
import shutil

import pytest


@pytest.mark.skipif(
    not os.environ.get("STUDIO_REQUIRE_MEDIA_TOOLS"), reason="only enforced where CI sets it"
)
@pytest.mark.parametrize("tool", ["ffmpeg", "ffprobe"])
def test_media_tools_are_installed(tool: str) -> None:
    assert shutil.which(tool), f"{tool} is missing: the Studio media tests would all skip"
