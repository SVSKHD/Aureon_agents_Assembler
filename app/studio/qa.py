"""Checks of a finished video before a person approves it (docs/54-studio.md).

Two halves. `run_qa` decodes the whole file once and stores what it measured with the asset: errors,
black, frozen and silent stretches, loudness. `report` compares those numbers and the revision's
timeline with the limits below whenever someone asks, so new limits need no new decoding.

A check answers pass, warn, fail or unknown. `fail` is for a broken file only and stops an approval
until the person accepts it by name; taste is a `warn`. What no program here can judge is listed in
FOR_A_PERSON and never reported as passed.
"""

from __future__ import annotations

import asyncio
import itertools
import math
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioRevision
from app.studio import compose, media, projects, renders
from app.studio.errors import StudioError
from app.studio.rendering import FILE_TIMEOUT_S, work_dir
from app.studio.run import JobRun, Outcome

KIND = "qa"
VERSION = 1
FOR_A_PERSON = ("facts", "pronunciation", "lip_sync", "spelling", "copyright", "taste")
LOUDNESS = (-18.0, -10.0)  # LUFS; the platforms turn everything to about -14
PEAK_DB = -0.5
FAST = 20.0  # letters per second
# Percent of a 9:16 picture that the apps cover with their own buttons and texts. Studio's own
# careful choice: the platforms publish no binding numbers for ordinary posts.
SAFE = {"left": 5.0, "right": 95.0, "top": 10.0, "bottom": 80.0}


# --- measuring ---------------------------------------------------------------------------------


def stretches(text: str, start: str, end: str, seconds: float) -> list[list[float]]:
    """[from, to] pairs of FFmpeg's metadata lines; one without an end lasts to the end."""
    out: list[list[float]] = []
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key == start:
            out.append([round(float(value), 2), round(seconds, 2)])
        elif key == end and out:
            out[-1][1] = round(float(value), 2)
    return [s for s in out if s[1] > s[0]]


def last(text: str, key: str) -> float | None:
    """The last finite value of a running measurement."""
    for line in reversed(text.splitlines()):
        if line.startswith(f"{key}=") and math.isfinite(v := float(line.partition("=")[2])):
            return v
    return None


def measured(picture: str, sound: str | None, seconds: float) -> dict[str, Any]:
    out: dict[str, Any] = {
        "readable": True, "seconds": seconds,
        "black": stretches(picture, "lavfi.black_start", "lavfi.black_end", seconds),
        "frozen": stretches(
            picture, "lavfi.freezedetect.freeze_start", "lavfi.freezedetect.freeze_end", seconds
        ),
    }  # fmt: skip
    if sound is not None:
        peak = last(sound, "lavfi.r128.true_peak")
        loud = last(sound, "lavfi.r128.I")
        out |= {
            "silent": stretches(sound, "lavfi.silence_start", "lavfi.silence_end", seconds),
            # -70 is where the measurement begins: nothing was heard.
            "loudness": None if loud is None or loud <= -70 else round(loud, 1),
            "peakDb": round(20 * math.log10(peak), 1) if peak else None,
        }
    return out


async def run_qa(run: JobRun) -> Outcome:
    brand, pid, aid = run.job.brand_id, str(run.job.project_id), run.job.payload["asset_id"]
    async with run.maker() as db:
        a = (await projects.get_assets(db, brand, pid, [aid]))[aid]
        db.expunge_all()
    if not a.media_type.startswith("video/"):
        raise StudioError(422, "not_a_video", "Only videos are checked.")
    await asyncio.to_thread(run.files.verify, a)
    src = run.files.path(a.path)
    facts = await run.tools.probe(src, a.media_type)

    def share(done: float) -> None:
        run.progress = int(95 * done)

    async with work_dir(run) as work:
        try:
            await run.tools.run(
                media.measure_args(src, sound=bool(facts.get("audio")), threads=run.tools.threads),
                cwd=work, timeout_s=FILE_TIMEOUT_S, stop=run.stop, seconds=facts["seconds"],
                on_part=share,
            )  # fmt: skip
        except StudioError as exc:
            if exc.code != "render_failed" or "could not be started" in exc.message:
                raise
            found: dict[str, Any] = {"readable": False, "seconds": facts["seconds"]}
        else:

            def read(name: str) -> str:
                path = Path(work / name)
                return path.read_text(errors="replace") if path.exists() else ""

            sound = await asyncio.to_thread(read, "sound.txt") if facts.get("audio") else None
            found = measured(
                await asyncio.to_thread(read, "picture.txt"), sound, float(facts["seconds"])
            )

    async def apply(db: AsyncSession) -> dict[str, Any]:
        await projects.get_project(db, brand, pid, lock=True)
        row = await db.get(StudioAsset, (brand, pid, aid), populate_existing=True)
        assert row is not None  # assets are never removed
        note = {"version": VERSION, "at": datetime.now(UTC).isoformat(), **found}
        row.meta = {**(row.meta or {}), "media": (row.meta or {}).get("media") or facts, "qa": note}
        return {"asset_id": aid, "readable": found["readable"]}

    return Outcome({}, apply)


# --- judging -----------------------------------------------------------------------------------

Check = dict[str, Any]


def _check(name: str, status: str, detail: str = "", **more: Any) -> Check:
    return {"id": name, "status": status, "detail": detail, **more}


def _at(rows: list[list[float]]) -> list[list[float]]:
    return rows[:20]


def file_checks(video: StudioAsset | None) -> list[Check]:
    names = ("readable", "format", "shape", "black", "frozen", "sound", "loudness")
    if video is None:
        return [_check(n, "unknown", "There is no finished video of this revision.") for n in names]
    m, q = (video.meta or {}).get("media") or {}, (video.meta or {}).get("qa")
    out = []
    odd = [
        what
        for what, ok in (
            ("codec", m.get("codec") == "h264"), ("audio", m.get("audio") in (None, "aac")),
            ("pixel format", m.get("pixelFormat") in (None, "yuv420p")),
            ("frame rate", m.get("constantRate")), ("pixel shape", m.get("squarePixels")),
        )
        if not ok
    ]  # fmt: skip
    out.append(
        _check("format", "warn", f"Unusual {', '.join(odd)}.") if odd else _check("format", "pass")
    )
    w, h = m.get("width") or 0, m.get("height") or 0
    good = w >= 720 and h and abs(w / h - 9 / 16) < 0.01
    out.append(_check("shape", "pass" if good else "warn", f"{w}x{h}"))
    if q is None:
        rest = [n for n in names if n not in ("format", "shape")]
        return out + [_check(n, "unknown", "Not measured yet.") for n in rest]
    if not q["readable"]:
        rest = [n for n in names if n not in ("format", "shape", "readable")]
        broken = _check("readable", "fail", "The file is damaged and stops playing.")
        return [broken, *out, *(_check(n, "unknown", "The file is damaged.") for n in rest)]
    out.insert(0, _check("readable", "pass"))
    total = max(q["seconds"], 0.01)
    black = sum(b - a for a, b in q["black"])
    if black > 0.9 * total:
        out.append(_check("black", "fail", "The picture is black.", at=_at(q["black"])))
    elif q["black"]:
        out.append(_check("black", "warn", f"{black:.1f} s are black.", at=_at(q["black"])))
    else:
        out.append(_check("black", "pass"))
    frozen = [r for r in q["frozen"] if not any(a <= r[0] and r[1] <= b for a, b in q["black"])]
    out.append(
        _check("frozen", "warn", "The picture stands still.", at=_at(frozen))
        if frozen
        else _check("frozen", "pass")
    )
    if "silent" not in q:
        out += [_check("sound", "warn", "There is no sound."), _check("loudness", "unknown")]
        return out
    silent = sum(b - a for a, b in q["silent"])
    if silent > 0.95 * total:
        out.append(_check("sound", "fail", "The sound is silent.", at=_at(q["silent"])))
    elif q["silent"]:
        detail = f"{silent:.1f} s are silent."
        out.append(_check("sound", "warn", detail, at=_at(q["silent"])))
    else:
        out.append(_check("sound", "pass"))
    loud, peak = q["loudness"], q["peakDb"]
    if loud is None:
        out.append(_check("loudness", "unknown"))
    else:
        ok = LOUDNESS[0] <= loud <= LOUDNESS[1] and (peak is None or peak <= PEAK_DB)
        detail = f"{loud} LUFS, peak {peak} dB."
        out.append(_check("loudness", "pass" if ok else "warn", detail))
    return out


def _letters(text: str) -> int:
    """Letters as a reader sees them: vowel signs of Telugu or Hindi belong to their letter."""
    return sum(1 for ch in text if not ch.isspace() and unicodedata.category(ch)[0] != "M")


def _placed(t: dict[str, Any]) -> list[tuple[dict[str, Any], int, int]]:
    """(visible clip, first frame, frame after its last) in the whole video."""
    at, starts = 0, {}
    for s in t["scenes"]:
        starts[s["id"]] = at
        at += s["duration"]
    hidden = {x["id"] for x in t["tracks"] if x.get("hidden")}
    out = []
    for c in t["clips"]:
        if not c.get("hidden") and c["trackId"] not in hidden:
            a = c["start"] + starts.get(c.get("sceneId"), 0)
            out.append((c, a, min(a + c["duration"], at)))
    return out


def _outside(t: dict[str, Any], c: dict[str, Any]) -> bool:
    """Is a text or logo, where it stands or moves to, under the apps' own buttons? An estimate:
    letters are taken as 0.55 of their size wide."""
    pose = {"x": 50.0, "y": 50.0, "scale": 1.0, **(c.get("transform") or {})}
    size = float((c.get("style") or {}).get("size") or 0) * pose["scale"]
    wide = high = 0.0
    if c["track"] != "logo":  # the editor breaks lines at 86 % of the width, 1.18 sizes apart
        lengths = [len(x) * 0.55 * size for x in str(c.get("text") or "").strip().split("\n")]
        lines = sum(max(1, math.ceil(x / 86)) for x in lengths)
        wide = min(max(lengths), 86) / 2
        high = lines * 1.18 * size * t["width"] / t["height"] / 2
    ends = {"x": [pose["x"]], "y": [pose["y"]]}
    for axis in ends:
        moves = [k for k in c.get("keyframes") or [] if k["prop"] == axis]
        if moves:  # where it comes to rest; flying in from outside is fine
            ends[axis] = [max(moves, key=lambda k: k["frame"])["value"]]
    x, y = float(ends["x"][0]), float(ends["y"][0])
    return (
        x - wide < SAFE["left"] or x + wide > SAFE["right"]
        or y - high < SAFE["top"] or y + high > SAFE["bottom"]
    )  # fmt: skip


def timeline_checks(
    rev: StudioRevision, assets: Mapping[str, StudioAsset], video: StudioAsset | None
) -> list[Check]:
    t = rev.timeline
    if t is None:
        why = "Part of the flattened picture: a person has to look."
        return [_check(n, "unknown", why) for n in ("length", "captions", "safe_area", "logo")]
    t = compose.expand(t)
    fps = float(t["fps"])
    total = sum(s["duration"] for s in t["scenes"])
    placed = _placed(t)
    out = []
    frames = ((video.meta or {}).get("media") or {}).get("frames") if video else None
    if frames is None:
        out.append(_check("length", "unknown"))
    else:
        same = frames == total
        detail = f"{frames} frames, the timeline has {total}."
        out.append(_check("length", "pass" if same else "fail", "" if same else detail))

    texts = [(c, a, b) for c, a, b in placed if (c.get("text") or "").strip()]
    subtitles = sorted((x for x in texts if x[0]["track"] == "subtitle"), key=lambda x: x[1])
    media_of = {k: (a.meta or {}).get("media") or {} for k, a in assets.items()}
    spoken = [c for c in renders.heard(t, media_of) if c["track"] == "voiceover"]
    problems = []
    if spoken and not subtitles:
        problems.append("There is narration but no captions.")
    fast = [c["id"] for c, a, b in subtitles if _letters(c["text"]) / ((b - a) / fps) > FAST]
    if fast:
        problems.append(f"{len(fast)} captions are too short to read.")
    over = [
        y[0]["id"] for x, y in itertools.pairwise(subtitles)
        if y[1] < x[2] and x[0]["trackId"] == y[0]["trackId"]
    ]  # fmt: skip
    if over:
        problems.append(f"{len(over)} captions overlap.")
    clips = (fast + over)[:50]
    status = "warn" if problems else "pass" if subtitles else "unknown"
    detail = " ".join(problems) or ("" if subtitles else "There is neither narration nor captions.")
    out.append(_check("captions", status, detail, clips=clips))

    if abs(t["width"] / t["height"] - 9 / 16) > 0.01:
        out.append(_check("safe_area", "unknown", "Only judged for 9:16."))
    else:
        signs = [c for c, _, _ in placed if c["track"] == "logo" or (c.get("text") or "").strip()]
        bad = [c["id"] for c in signs if _outside(t, c)]
        detail = f"{len(bad)} texts or logos may be covered by the app." if bad else ""
        out.append(_check("safe_area", "warn" if bad else "pass", detail, clips=bad[:50]))

    shown = [False] * total
    for c, a, b in placed:
        if c["track"] == "logo" and (c.get("transform") or {}).get("opacity", 1) > 0:
            shown[a:b] = [True] * (b - a)
    part = sum(shown) / total
    out.append(
        _check("logo", "pass", f"In {part:.0%} of the video.")
        if part
        else _check("logo", "warn", "There is no logo layer.")
    )
    return out


def rights_check(rev: StudioRevision, assets: Mapping[str, StudioAsset]) -> Check:
    used = [assets[i] for i in rev.asset_hashes if i in assets]
    bare = [a.id for a in used if not a.license.strip() and not (a.meta or {}).get("library")]
    detail = f"{len(bare)} files have no licence noted." if bare else ""
    return _check("rights", "warn" if bare else "pass", detail, assets=bare[:50])


def report(
    rev: StudioRevision, assets: Mapping[str, StudioAsset], video: StudioAsset | None
) -> tuple[str, list[Check]]:
    """(fail | warn | unknown | pass, checks)."""
    rows = [*file_checks(video), *timeline_checks(rev, assets, video), rights_check(rev, assets)]
    has = {r["status"] for r in rows}
    measured_yet = video is not None and (video.meta or {}).get("qa") is not None
    if "fail" in has:
        return "fail", rows
    if not measured_yet:
        return "unknown", rows
    return ("warn" if "warn" in has else "pass"), rows
