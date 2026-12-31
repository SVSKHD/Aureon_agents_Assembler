"""When every word of a recording is said (docs/61-studio-speech.md).

The words are kept with the file they belong to (`meta.speech`). They come from
- a `speech` job: a recogniser on this server, from a folder on the media disk, without network; or
- whoever knows them already (a production that made the narration): `PUT .../words`.
A known script corrects how words are written, never when they are said."""

from __future__ import annotations

import asyncio
import json
import sys
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.python_only import check_model_call_allowed
from app.models.studio import StudioAsset
from app.music.contracts import MediaError
from app.music.media import run_tool
from app.studio import media, projects
from app.studio.errors import StudioError
from app.studio.rendering import work_dir
from app.studio.run import Cancelled, JobRun, Outcome, RetryLater
from app.studio.settings import StudioSettings

MAX_WORDS = 20_000
# Two and a half times as long as the recording is what listening takes on this server, and exports
# wait in the same lane meanwhile.
MAX_SECONDS = 600.0
MAX_GIVEN = 3600.0  # of words that are known already
RATE = 16_000
MEMORY_MB = 1900
MAIN = Path(__file__).with_name("speech_main.py")
NOTE = ".speech.json"
Word = list[Any]  # [text, begins, ends, how sure 0..1]


@dataclass(frozen=True, slots=True)
class Hearing:
    packages: Path
    model: Path


def find(s: StudioSettings, language: str | None) -> Hearing | None:
    """The recogniser for a language: <folder>/site and <folder>/models/<language or "any">."""
    if not s.STUDIO_SPEECH_DIR:
        return None
    root = Path(s.STUDIO_SPEECH_DIR)
    for name in (language, "any"):
        model = root / "models" / str(name)
        if name and (model / "model.bin").is_file() and (root / "site").is_dir():
            return Hearing(root / "site", model)
    return None


def languages(files_root: Path, s: StudioSettings) -> list[str]:
    """What this server hears. The API may run without the folder; the note says it then."""
    if not s.STUDIO_SPEECH_DIR:
        return []
    root = Path(s.STUDIO_SPEECH_DIR) / "models"
    try:
        if root.is_dir():
            return sorted(p.name for p in root.iterdir() if (p / "model.bin").is_file())
        said = json.loads((files_root / NOTE).read_text())
        return [str(x) for x in said][:50]
    except (OSError, ValueError, TypeError):
        return []


def announce(files_root: Path, s: StudioSettings) -> None:
    new = files_root / f"{NOTE}.new"
    new.write_text(json.dumps(languages(files_root, s)))
    new.replace(files_root / NOTE)


def understands(have: list[str], language: str | None) -> bool:
    return "any" in have or (language is not None and language in have)


def plain(text: str) -> str:
    """What two spellings of a word have in common. Marks belong to it: Telugu vowels are marks."""
    return "".join(
        c for c in unicodedata.normalize("NFC", text).casefold()
        if unicodedata.category(c)[0] in "LMN"
    )  # fmt: skip


def _alike(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _near(heard: list[Word], given: list[str]) -> list[Word]:
    """A stretch that was heard differently: each word finds the one it sounds like, also when one
    was heard as two or the reverse. The rest stays as it was heard."""
    n, m = len(heard), len(given)
    if n * m > 4000:
        return heard
    a, b = [plain(w[0]) for w in heard], [plain(w) for w in given]
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    step: list[list[tuple[int, int]]] = [[(1, 0)] * (m + 1) for _ in range(n + 1)]
    for i in range(n, -1, -1):
        for j in range(m, -1, -1):
            for di, dj in ((1, 0), (0, 1), (1, 1), (2, 1), (1, 2)):
                if i + di > n or j + dj > m:
                    continue
                gain = 0.0
                if di and dj:
                    x, y = "".join(a[i : i + di]), "".join(b[j : j + dj])
                    like = _alike(x, y)
                    # Two words are one only when their letters say so.
                    if like < (0.5 if di == dj else 0.8):
                        continue
                    gain = like * len(y)
                if gain + best[i + di][j + dj] > best[i][j]:
                    best[i][j], step[i][j] = gain + best[i + di][j + dj], (di, dj)
    out: list[Word] = []
    i = j = 0
    while i < n:
        di, dj = step[i][j] if j < m else (1, 0)
        if di and dj:
            first, last, sure = (
                heard[i][1],
                heard[i + di - 1][2],
                min(w[3] for w in heard[i : i + di]),
            )
            texts = given[j : j + dj]
            size, at = sum(len(t) for t in texts), 0
            for t in texts:  # the time is shared out by length
                ends = at + len(t)
                span = [round(first + (last - first) * x / size, 3) for x in (at, ends)]
                out.append([t, *span, sure])
                at = ends
        elif di:
            out.append(heard[i])
        i, j = i + di, j + dj
    return out


def align(heard: list[Word], script: str) -> list[Word]:
    """The words of the script at the times they were heard. What was said without standing in the
    script stays as it was heard; what stands there and was not heard is left out, for a word
    without a time would be a guess."""
    given = [w for w in script.split() if plain(w)]
    a, b = [plain(w[0]) for w in heard], [plain(w) for w in given]
    out: list[Word] = []
    for op, i, j, k, m in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out += [[t, *w[1:]] for w, t in zip(heard[i:j], given[k:m], strict=True)]
        elif op == "delete":
            out += heard[i:j]
        elif op == "replace":
            out += _near(heard[i:j], given[k:m])
    return out


def checked(words: list[Word], seconds: float) -> list[Word]:
    """In order, inside the file, none before the end of the one before it."""
    if len(words) > MAX_WORDS:
        raise StudioError(413, "too_many_words", f"A file may have {MAX_WORDS} words.")
    out, before = [], 0.0
    for t, a, b, p in words:
        a, b = max(before, min(float(a), seconds)), min(float(b), seconds)
        if b > a:
            out.append([t, round(a, 3), round(b, 3), p])
            before = b
    return out


def sound_of(asset: StudioAsset, most: float = MAX_SECONDS) -> float:
    """Its length, when there is something to hear."""
    facts = (asset.meta or {}).get("media") or {}
    seconds = float(facts.get("seconds") or 0)
    if facts.get("audio") in (None, "", "None", "unknown") or seconds <= 0:
        raise StudioError(422, "no_sound", "This file has no sound.")
    if seconds > most:
        raise StudioError(422, "too_long", f"At most {most / 60:.0f} minutes.")
    return seconds


async def keep(
    db: AsyncSession, brand: str, project_id: str, asset_id: str, note: dict[str, Any],
    *, asked: datetime | None = None,
) -> bool:  # fmt: skip
    """`asked`: when listening was asked for. Words that somebody gave since then stay."""
    await projects.get_project(db, brand, project_id, lock=True)  # as everyone who writes `meta`
    a = await db.get(StudioAsset, (brand, project_id, asset_id), with_for_update=True,
                     populate_existing=True)  # fmt: skip
    if a is None:
        raise StudioError(404, "asset_not_found", "This file is not in this project.")
    there = (a.meta or {}).get("speech")
    if asked is not None and there and there["source"] == "given":
        if datetime.fromisoformat(there["made_at"]) >= asked.replace(microsecond=0):
            return False
    made = datetime.now(UTC).isoformat(timespec="seconds")
    a.meta = {**(a.meta or {}), "speech": {**note, "made_at": made}}
    return True


async def run_speech(run: JobRun) -> Outcome:
    brand, pid, p = run.job.brand_id, str(run.job.project_id), run.job.payload
    aid, language = str(p["asset_id"]), p.get("language")
    check_model_call_allowed("studio.speech")
    how = await asyncio.to_thread(find, run.studio, language)
    if how is None:
        raise StudioError(409, "speech_disabled", "No recogniser for this language is here.")
    async with run.maker() as db:
        asset = (await projects.get_assets(db, brand, pid, [aid]))[aid]
        db.expunge_all()
    seconds = sound_of(asset)
    await run.verify(asset)
    s = run.settings.model_copy(update={"MUSIC_FFMPEG_MEMORY_MB": MEMORY_MB})

    def share(block: dict[str, str]) -> None:
        if (done := block.get("out_time_us", "")).isdigit():
            run.progress = min(95, 5 + int(90 * int(done) / 1e6 / seconds))

    async with work_dir(run) as work:
        pcm, out = work / "sound.pcm", work / "words.json"
        await run.tools.run(
            media.pcm_args(run.files.path(asset.path), pcm, rate=RATE, seconds=seconds,
                           threads=run.tools.threads),
            cwd=work, timeout_s=600, stop=run.stop,
        )  # fmt: skip
        argv = [
            "nice", "-n", "19", sys.executable, "-I", str(MAIN), str(how.packages),
            str(how.model), str(pcm), language or "-", str(run.tools.threads), str(out),
        ]  # fmt: skip
        try:
            await run_tool(s, argv, cwd=work, timeout_s=120 + 8 * seconds, on_progress=share,
                           cancel=run.stop)  # fmt: skip
            said = json.loads(await asyncio.to_thread(out.read_text))
        except MediaError as exc:
            if exc.code == "cancelled":
                raise Cancelled from exc
            if exc.code == "tool_timeout":
                raise RetryLater("speech_timeout", "Listening took too long.", 300) from exc
            raise StudioError(503, "speech_failed", "The recording could not be heard.") from exc
        await run.unchanged()
    words = said["words"]
    script = str(p.get("script") or "")
    # A text many times as long as what was said is another text, and comparing them takes minutes.
    if script and len(script.split()) <= 3 * len(words) + 200:
        words = await asyncio.to_thread(align, words, script)
    else:
        script = ""
    note = {
        "language": said["language"], "source": "heard", "words": checked(words, seconds),
        "script": bool(script),
    }  # fmt: skip
    asked = run.job.created_at

    async def apply(db: AsyncSession) -> dict[str, Any]:
        if not await keep(db, brand, pid, aid, note, asked=asked):
            return {"asset_id": aid, "words": None, "language": note["language"], "kept": True}
        return {"asset_id": aid, "words": len(note["words"]), "language": note["language"]}

    return Outcome({}, apply)
