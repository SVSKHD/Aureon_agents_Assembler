"""What a timeline draws of a file: a strip of small pictures and the loudness of its sound.

Both are made once per content by a job of the `preview` lane and kept with the rendered pieces
(cache/<brand>/), so they may be removed at any time and are then made again. How they look follows
from the file's registered facts alone; nothing about them is stored in the database.

strip   one JPEG, tiles in rows: tile n shows about the time n * every
wave    one byte for every 10 ms: the loudest sample, 0..255
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from app.models.studio import StudioAsset
from app.studio import media, projects
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.rendering import work_dir
from app.studio.run import JobRun, Outcome

MAX_TILES = 120
COLUMNS = 10
TILE_HEIGHT = 96
SHORTEST_STEP = 0.5
POINTS_PER_SECOND = 100
RATE = 8000
# A longer sound (a podcast) gets no wave; the picture strip only gets coarser.
MAX_WAVE_SECONDS = 2 * 3600
TIMEOUT_S = 1800.0


@dataclass(frozen=True, slots=True)
class Strip:
    key: str
    every: float
    tiles: int
    columns: int
    rows: int
    tile_width: int
    tile_height: int


@dataclass(frozen=True, slots=True)
class Wave:
    key: str
    points: int
    points_per_second: int


def strip_of(asset: StudioAsset) -> Strip | None:
    facts = (asset.meta or {}).get("media") or {}
    seconds = float(facts.get("seconds") or 0)
    if facts.get("kind") != "video" or seconds <= 0:
        return None
    every = max(SHORTEST_STEP, round(seconds / MAX_TILES + 0.005, 2))
    tiles = min(MAX_TILES, max(1, math.ceil(seconds / every)))
    width = min(256, max(16, 2 * round(TILE_HEIGHT * facts["width"] / facts["height"] / 2)))
    columns = min(COLUMNS, tiles)
    look = [every, tiles, columns, width, TILE_HEIGHT]
    return Strip(
        hash_obj(["strip-1", asset.sha256, look]), every, tiles, columns,
        math.ceil(tiles / columns), width, TILE_HEIGHT,
    )  # fmt: skip


def wave_of(asset: StudioAsset) -> Wave | None:
    facts = (asset.meta or {}).get("media") or {}
    seconds = float(facts.get("seconds") or 0)
    if not facts.get("audio") or not 0 < seconds <= MAX_WAVE_SECONDS:
        return None
    points = math.ceil(seconds * POINTS_PER_SECOND)
    key = hash_obj(["wave-1", asset.sha256, points, POINTS_PER_SECOND])
    return Wave(key, points, POINTS_PER_SECOND)


def wanted(facts: dict[str, Any]) -> bool:
    return facts.get("kind") == "video" or bool(facts.get("audio"))


def ready(files: StudioFiles, asset: StudioAsset) -> bool:
    strip, wave = strip_of(asset), wave_of(asset)
    return not (
        (strip and files.cached(asset.brand_id, strip.key, ".jpg") is None)
        or (wave and files.cached(asset.brand_id, wave.key, ".wave") is None)
    )


def peaks(raw: Path, points: int) -> bytes:
    """The loudest sample of every 10 ms, exactly `points` of them."""
    step = RATE // POINTS_PER_SECOND
    size = min(raw.stat().st_size // 2, points * step)
    out = np.zeros(points, np.uint8)
    if size:
        pcm = np.memmap(raw, "<i2", "r", shape=(size,))
        for at in range(0, size, step * 6000):  # a minute at a time
            part = np.abs(np.asarray(pcm[at : at + step * 6000]).astype(np.int32))
            part = np.pad(part, (0, -len(part) % step)).reshape(-1, step).max(1)
            first = at // step
            out[first : first + len(part)] = np.minimum(part >> 7, 255)
    return out.tobytes()


async def run_overview(run: JobRun) -> Outcome:
    brand, pid = run.job.brand_id, str(run.job.project_id)
    asset_id = str(run.job.payload["asset_id"])
    async with run.maker() as db:
        asset = (await projects.get_assets(db, brand, pid, [asset_id]))[asset_id]
        db.expunge_all()
    strip, wave = strip_of(asset), wave_of(asset)
    if strip is None and wave is None:
        raise StudioError(422, "no_overview", "Only videos and sounds have an overview.")
    if await asyncio.to_thread(ready, run.files, asset):
        return Outcome({"asset_id": asset_id, "reused": True})
    await run.verify(asset)

    def share(done: float) -> None:
        run.progress = int(95 * done)

    seconds, src = float(asset.meta["media"]["seconds"]), run.files.path(asset.path)
    async with work_dir(run) as work:
        if strip:
            picture = work / "strip.jpg"
            argv = media.strip_args(
                src, picture, every=strip.every, tiles=strip.tiles, columns=strip.columns,
                rows=strip.rows, width=strip.tile_width, height=strip.tile_height,
                threads=run.tools.threads,
            )  # fmt: skip
            await run.tools.run(
                argv, cwd=work, timeout_s=TIMEOUT_S, stop=run.stop, seconds=seconds, on_part=share
            )
            await run.unchanged()
            await asyncio.to_thread(run.files.cache, picture, brand, strip.key, ".jpg")
        if wave:
            run.check()
            sound, made = work / "sound.pcm", work / "wave.bin"
            argv = media.pcm_args(
                src, sound, rate=RATE, seconds=wave.points / POINTS_PER_SECOND,
                threads=run.tools.threads,
            )  # fmt: skip
            await run.tools.run(argv, cwd=work, timeout_s=TIMEOUT_S, stop=run.stop)
            made.write_bytes(await asyncio.to_thread(peaks, sound, wave.points))
            await run.unchanged()
            await asyncio.to_thread(run.files.cache, made, brand, wave.key, ".wave")
    return Outcome({"asset_id": asset_id, "reused": False})
