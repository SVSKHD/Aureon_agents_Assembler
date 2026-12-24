"""Learning Studio (docs/51-learning.md; the app's docs/learning-api.md). Prefix /api/v1/learning.

Evidence (append-only practice and assessment outcomes), mastery and dashboard indicators
computed from it, Memory Lab cards with spaced repetition, preferences, export and delete-all.

Session cookie on every route, CSRF on every write. Every row is the caller's own: another
account's id is 404, admins included. Errors are {"detail": {"code", "message"}}. Writes carry
a `client_id`; replaying one returns what the first request stored.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from app.api.ui import ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.core.logging import get_logger
from app.schemas import learning as s
from app.schemas.common import Page
from app.services import audit
from app.services import learning as svc
from app.services.audit import ClientInfo

UI_MODULE = ui_module("learning", label="Learning", group="personal", icon="school", order=32)
router = APIRouter(prefix="/v1/learning", tags=["learning"])
log = get_logger("api.learning")

Limit = Annotated[int, Query(ge=1, le=500)]
Offset = Annotated[int, Query(ge=0)]
Concept = Annotated[str, Path(pattern=s.CONCEPT_PATTERN, max_length=160)]
ConceptQ = Annotated[str | None, Query(pattern=s.CONCEPT_PATTERN, max_length=160)]
PackQ = Annotated[str | None, Query(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
ERRORS: dict[int | str, dict[str, Any]] = {404: {}, 422: {}}


async def _run[T](work: Awaitable[T]) -> T:
    try:
        return await work
    except svc.LearningError as exc:
        raise HTTPException(exc.status, exc.detail()) from None


@router.get("/progress", response_model=s.ProgressOut)
async def progress(db: DbSession, current: Current) -> s.ProgressOut:
    """Dashboard indicators (each with its evidence count and what it measures), concepts per
    level for each language pack, recent evidence and the Memory Lab queue size."""
    return await svc.progress(db, current.user.id)


@router.get("/concepts", response_model=list[s.ConceptStateOut])
async def concepts(db: DbSession, current: Current, pack: PackQ = None) -> list[s.ConceptStateOut]:
    """Every concept you have practised (optionally one pack) with its skills and level."""
    return await svc.concept_states(db, current.user.id, pack)


@router.get("/concepts/{concept}", response_model=s.ConceptDetailOut)
async def concept(concept: Concept, db: DbSession, current: Current) -> s.ConceptDetailOut:
    """One concept: skills, level, what is missing for mastery, and the evidence behind it
    (each row with its credit and why it counted that much)."""
    return await svc.concept_detail(db, current.user.id, concept)


@router.post("/evidence", response_model=s.EvidenceResult, status_code=201, responses=ERRORS)
async def add_evidence(
    body: s.EvidenceIn, db: DbSession, current: CsrfProtected
) -> s.EvidenceResult:
    """Records one outcome. Returns the concept's state before and after, so the app can show
    what changed and why."""
    return await _run(svc.add_evidence(db, current.user.id, body))


@router.get("/evidence", response_model=Page[s.EvidenceOut])
async def list_evidence(
    db: DbSession, current: Current, concept: ConceptQ = None, limit: Limit = 50, offset: Offset = 0
) -> Page[s.EvidenceOut]:
    """Learning history, newest first."""
    return await svc.list_evidence(db, current.user.id, concept, limit, offset)


@router.get("/preferences", response_model=s.PreferencesOut)
async def get_preferences(db: DbSession, current: Current) -> s.PreferencesOut:
    return await svc.get_prefs(db, current.user.id)


@router.put("/preferences", response_model=s.PreferencesOut, responses={422: {}})
async def put_preferences(
    body: s.PreferencesIn, db: DbSession, current: CsrfProtected
) -> s.PreferencesOut:
    """Partial update: only the fields sent change."""
    return await svc.put_prefs(db, current.user.id, body)


@router.get("/cards", response_model=Page[s.CardOut])
async def list_cards(
    db: DbSession,
    current: Current,
    due_on: Annotated[date | None, Query()] = None,
    concept: ConceptQ = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> Page[s.CardOut]:
    """Memory Lab cards, soonest due first; `due_on` lists those due on or before that day."""
    return await svc.list_cards(db, current.user.id, due_on, concept, limit, offset)


@router.post("/cards", response_model=s.CardOut, status_code=201, responses=ERRORS)
async def create_card(body: s.CardIn, db: DbSession, current: CsrfProtected) -> s.CardOut:
    return await _run(svc.create_card(db, current.user.id, body))


@router.patch("/cards/{card_id}", response_model=s.CardOut, responses=ERRORS)
async def patch_card(
    card_id: uuid.UUID, body: s.CardPatch, db: DbSession, current: CsrfProtected
) -> s.CardOut:
    return await _run(svc.patch_card(db, current.user.id, card_id, body))


@router.delete("/cards/{card_id}", status_code=204, responses=ERRORS)
async def delete_card(card_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> Response:
    await _run(svc.delete_card(db, current.user.id, card_id))
    return Response(status_code=204)


@router.post("/cards/{card_id}/review", response_model=s.ReviewOut, responses=ERRORS)
async def review_card(
    card_id: uuid.UUID, body: s.ReviewIn, db: DbSession, current: CsrfProtected
) -> s.ReviewOut:
    """Grades one review (again / hard / good / easy): reschedules the card and records the
    review as evidence (self-graded)."""
    return await _run(svc.review_card(db, current.user.id, card_id, body))


@router.get("/export", responses={200: {"content": {"application/json": {}}}})
async def export(request: Request, db: DbSession, current: Current) -> JSONResponse:
    """All of your learning data as a JSON download. Audited (counts only)."""
    data = await svc.export(db, current.user.id)
    audit.record(
        db,
        "learning_exported",
        ClientInfo.from_request(request),
        actor_user_id=current.user.id,
        details={k: len(v) for k, v in data.items() if isinstance(v, list)},
    )
    await db.commit()
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": f'attachment; filename="learning-export-{stamp}.json"',
            "Cache-Control": "no-store",
        },
    )


@router.delete("/data", responses={422: {}})
async def delete_data(
    body: s.DeleteAllIn, request: Request, db: DbSession, current: CsrfProtected
) -> dict[str, dict[str, int]]:
    """Deletes all of your learning data. `confirm` must be exactly "delete my learning data"."""
    counts = await svc.delete_all(db, current.user.id)
    audit.record(
        db,
        "learning_data_deleted",
        ClientInfo.from_request(request),
        actor_user_id=current.user.id,
        details={"deleted": counts},
    )
    await db.commit()
    log.info("learning_data_deleted", rows=sum(counts.values()))
    return {"deleted": counts}


__all__ = ["router"]
