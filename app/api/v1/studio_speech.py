"""When each word of a recording is said (docs/61-studio-speech.md).

GET  .../projects/{id}/assets/{asset_id}/words     the words and their times
POST .../projects/{id}/assets/{asset_id}/words     listen to it (a job)
PUT  .../projects/{id}/assets/{asset_id}/words     words somebody has already
"""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter

from app.api.v1.studio import HIDDEN, AssetIdPath, FilesDep, Heavy, ProjectId, StudioRoute
from app.api.v1.studio_editor import MAX_OPEN_LONG, PROJECT, queue_work
from app.auth.deps import DbSession
from app.models.studio import StudioAsset
from app.schemas.studio import StudioJobOut
from app.schemas.studio_speech import StudioHearIn, StudioWordsIn, StudioWordsOut
from app.studio import projects, speech
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
WORDS = PROJECT + "/assets/{asset_id}/words"


def _out(a: StudioAsset, hears: list[str]) -> dict[str, Any]:
    s = (a.meta or {}).get("speech") or {}
    return {
        "hears": hears, "words": s.get("words"), "language": s.get("language"),
        "source": s.get("source"), "script": bool(s.get("script")), "made_at": s.get("made_at"),
    }  # fmt: skip


@router.get(WORDS, response_model=StudioWordsOut, openapi_extra=HIDDEN)
async def get_words(
    project_id: ProjectId, asset_id: AssetIdPath, ctx: CanView, db: DbSession, files: FilesDep,
    studio: StudioSettingsDep,
) -> Any:  # fmt: skip
    """The words of this file with their times, and which languages could be heard here."""
    a = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    return _out(a, await anyio.to_thread.run_sync(speech.languages, files.root, studio))


@router.post(
    WORDS, response_model=StudioJobOut, status_code=202, openapi_extra=HIDDEN, dependencies=[Heavy]
)
async def hear_words(
    project_id: ProjectId, asset_id: AssetIdPath, body: StudioHearIn, ctx: CanEdit, db: DbSession,
    files: FilesDep, studio: StudioSettingsDep,
) -> Any:  # fmt: skip
    """Listen to a recording on this server. Uses no AI service and no tokens."""
    hears = await anyio.to_thread.run_sync(speech.languages, files.root, studio)
    if not speech.understands(hears, body.language):
        raise StudioError(409, "speech_disabled", "This server cannot hear this language now.")
    await projects.get_project(db, ctx.brand, project_id, active=True)
    a = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    speech.sound_of(a)
    if not a.available:
        raise StudioError(409, "asset_missing", "The file is not on this server now.")
    if (a.meta or {}).get("speech") and not body.again:
        raise StudioError(409, "words_exist", "The words of this file are known already.")
    ask = {"asset_id": asset_id, "language": body.language, "script": body.script or None}
    return await queue_work(db, ctx, project_id, "speech", ask, repeat=True, max_open=MAX_OPEN_LONG)


@router.put(WORDS, response_model=StudioWordsOut, openapi_extra=HIDDEN)
async def put_words(
    project_id: ProjectId, asset_id: AssetIdPath, body: StudioWordsIn, ctx: CanEdit,
    db: DbSession, files: FilesDep, studio: StudioSettingsDep,
) -> Any:  # fmt: skip
    """Words and times that are known already. They take the place of what was heard."""
    await projects.get_project(db, ctx.brand, project_id, active=True)
    a = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    words = speech.checked([list(w) for w in body.words], speech.sound_of(a, speech.MAX_GIVEN))
    note = {"language": body.language, "source": "given", "words": words, "script": True}
    await speech.keep(db, ctx.brand, project_id, asset_id, note)
    ctx.record(db, "words_set", project=project_id, asset=asset_id, words=len(words))
    await db.commit()
    a = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    return _out(a, await anyio.to_thread.run_sync(speech.languages, files.root, studio))
