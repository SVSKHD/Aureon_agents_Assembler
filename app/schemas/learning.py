"""Learning Studio API shapes (docs/51-learning.md; contract: the app's docs/learning-api.md).

Inputs forbid unknown fields and cap every size.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from itertools import pairwise
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.learning.mastery import Level, Skill
from app.models.learning import ACTIVITIES, CARD_KINDS, CARD_SOURCES

CONCEPT_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}(\.[a-z0-9][a-z0-9_-]{0,47}){1,4}$"
ITEM_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$"
VERSION_PATTERN = r"^\d{1,4}(\.\d{1,4}){0,2}$"
CLIENT_ID = r"^[A-Za-z0-9_-]{8,64}$"
MAX_DETAIL = 2048

Activity = Literal[ACTIVITIES]  # type: ignore[valid-type]
CardKind = Literal[CARD_KINDS]  # type: ignore[valid-type]
CardSource = Literal[CARD_SOURCES]  # type: ignore[valid-type]
Mode = Literal["mentor", "practice", "exam"]
Grade = Literal["again", "hard", "good", "easy"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceIn(_In):
    client_id: str = Field(pattern=CLIENT_ID)
    concept: str = Field(pattern=CONCEPT_PATTERN, max_length=160)
    pack_version: str = Field(pattern=VERSION_PATTERN)
    item_id: str = Field(pattern=ITEM_PATTERN)
    activity: Activity
    mode: Mode = "practice"
    outcome: Literal["pass", "partial", "fail"]
    score: float = Field(ge=0, le=1)
    attempt: int = Field(default=1, ge=1, le=999)
    hints_used: int = Field(default=0, ge=0, le=99)
    solution_shown: bool = False
    verified_by: Literal["tests", "exact", "ai", "self"]
    duration_ms: int | None = Field(default=None, ge=0, le=6 * 3600 * 1000)
    detail: dict[str, Any] = Field(default_factory=dict)

    @field_validator("detail")
    @classmethod
    def _small(cls, v: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(v, default=str)) > MAX_DETAIL:
            raise ValueError(f"detail must be at most {MAX_DETAIL} bytes of JSON")
        return v

    @field_validator("verified_by")
    @classmethod
    def _self_only_for_cards(cls, v: str, info: Any) -> str:
        act = info.data.get("activity")
        if v == "self" and act not in ("flashcard", "reverse_card"):
            raise ValueError("only flashcard reviews may be self-graded")
        return v


class EvidenceOut(BaseModel):
    id: uuid.UUID
    concept: str
    pack: str
    pack_version: str
    item_id: str
    activity: str
    skill: Skill | None
    mode: str
    outcome: str
    score: float
    attempt: int
    hints_used: int
    solution_shown: bool
    verified_by: str
    duration_ms: int | None
    detail: dict[str, Any]
    credit: float
    why: str
    created_at: datetime


class SkillScoreOut(BaseModel):
    value: float | None
    n: int


class ConceptStateOut(BaseModel):
    concept: str
    pack: str
    level: Level
    skills: dict[Skill, SkillScoreOut]
    missing: list[str]
    evidence: int
    last_at: datetime | None


class ConceptDetailOut(ConceptStateOut):
    history: list[EvidenceOut]


class EvidenceResult(BaseModel):
    evidence: EvidenceOut
    before: ConceptStateOut
    after: ConceptStateOut
    replayed: bool


class IndicatorOut(BaseModel):
    key: str
    value: float | None
    n: int
    basis: str


class ProgressOut(BaseModel):
    computed_at: datetime
    indicators: list[IndicatorOut]
    packs: dict[str, dict[str, int]]
    recent: list[EvidenceOut]
    cards_due: int
    cards_total: int


class PreferencesIn(_In):
    intervals: list[int] | None = Field(default=None, min_length=1, max_length=12)
    ai_enabled: bool | None = None
    mentor_language: Literal["en", "te"] | None = None
    voice: dict[str, str] | None = None
    revision_suggestions: Literal["off", "ask"] | None = None

    @field_validator("intervals")
    @classmethod
    def _increasing(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return v
        if any(d < 1 or d > 365 for d in v) or any(b <= a for a, b in pairwise(v)):
            raise ValueError("intervals must be increasing whole days between 1 and 365")
        return v

    @field_validator("voice")
    @classmethod
    def _voice(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        if set(v) - {"en", "te"} or any(len(x) > 120 for x in v.values()):
            raise ValueError("voice maps en / te to a voice name (at most 120 characters)")
        return v


class PreferencesOut(BaseModel):
    intervals: list[int]
    ai_enabled: bool
    ai_enabled_at: datetime | None
    mentor_language: str
    voice: dict[str, str]
    revision_suggestions: str
    updated_at: datetime | None


class CardIn(_In):
    client_id: str | None = Field(default=None, pattern=CLIENT_ID)
    concept: str = Field(pattern=CONCEPT_PATTERN, max_length=160)
    kind: CardKind
    front: str = Field(min_length=1, max_length=4000)
    back: str = Field(min_length=1, max_length=8000)
    source: CardSource = "lesson"
    source_ref: str | None = Field(default=None, max_length=96)
    on: date


class CardPatch(_In):
    front: str | None = Field(default=None, min_length=1, max_length=4000)
    back: str | None = Field(default=None, min_length=1, max_length=8000)


class CardOut(BaseModel):
    id: uuid.UUID
    concept: str
    kind: str
    front: str
    back: str
    source: str
    source_ref: str | None
    stage: int
    ease: float
    interval_days: int
    due_on: date
    reps: int
    lapses: int
    last_review_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ReviewIn(_In):
    client_id: str = Field(pattern=CLIENT_ID)
    grade: Grade
    on: date
    pack_version: str = Field(pattern=VERSION_PATTERN)
    duration_ms: int | None = Field(default=None, ge=0, le=3600 * 1000)


class ReviewOut(BaseModel):
    card: CardOut
    evidence: EvidenceOut
    replayed: bool


class DeleteAllIn(_In):
    confirm: Literal["delete my learning data"]
