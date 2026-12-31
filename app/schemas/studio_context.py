"""What a project and a brand know about themselves, and the tasks of AI agents (docs/59).

Lists that grow are maps by id, so that one entry can be changed or removed (null) without
sending the others: `changes` is a JSON merge patch.
"""

# ruff: noqa: RUF012 (pydantic copies defaults)
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.schemas.studio import In, Out
from app.studio.documents import IDENT

Line = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
Words = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")]
Lines = Annotated[list[Line], Field(max_length=50)]
More = Annotated[dict[str, Any], Field(description="Anything the other fields have no place for")]
Ident = Annotated[str, StringConstraints(pattern=IDENT)]


def _http(url: str) -> str:
    if url and not url.startswith(("https://", "http://")):
        raise ValueError("a link must begin with https:// or http://")
    return url


Url = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]

# --- a project's sections ----------------------------------------------------------------------


class ContextBrief(In):
    """What the video is for."""

    topic: Line = ""
    goal: Words = ""
    audience: Line = ""
    message: Words = ""
    hook: Words = ""
    call_to_action: Line = ""
    format: Line = ""
    language: Line = ""
    seconds: float | None = Field(default=None, gt=0, le=1800)
    must: Lines = []
    avoid: Lines = []
    series: Line = Field(default="", description="The series and the part, for a teaser")
    more: More = {}


class ContextSource(In):
    title: Line
    url: Url = ""
    publisher: Line = ""
    year: int | None = Field(default=None, ge=1500, le=2200)
    finding: Words = ""
    limits: Words = Field(default="", description="What it does not show")

    _link = field_validator("url")(_http)


class ContextClaim(In):
    text: Words
    source_ids: list[Key] = Field(default=[], max_length=20)
    strength: Literal["strong", "moderate", "weak", "open"] = "open"
    scene_ids: list[Ident] = Field(default=[], max_length=50)


class ContextResearch(In):
    sources: dict[Key, ContextSource] = Field(default={}, max_length=60)
    claims: dict[Key, ContextClaim] = Field(default={}, max_length=60)
    open_questions: Lines = []
    more: More = {}


class ContextDirection(In):
    """How it looks and sounds."""

    style: Words = ""
    pace: Words = ""
    typography: Words = ""
    colour: Words = ""
    camera: Words = ""
    lighting: Words = ""
    transitions: Words = ""
    music: Words = ""
    sound: Words = ""
    narration: Words = ""
    skills: list[Key] = Field(
        default=[], max_length=20, description="The craft skills this project needs; load no others"
    )
    more: More = {}


class ContextShot(In):
    """A shot and what it is made from, so that it can be made again with one thing changed."""

    scene_id: Ident | None = None
    clip_id: Ident | None = None
    engine: Literal["studio", "blender", "html", "footage", "other"]
    description: Words = ""
    # The parameters of the engine's own file: camera, light, animation, model.
    spec: dict[str, Any] = {}
    asset_id: Ident | None = Field(default=None, description="The file that was made from it")
    made_from: Line = Field(default="", description="Fingerprint of the spec the file was made of")


class ContextShots(In):
    shots: dict[Key, ContextShot] = Field(default={}, max_length=80)
    more: More = {}


class ContextGraphic(In):
    scene_id: Ident | None = None
    kind: Line
    data: dict[str, Any] = {}
    source_ids: list[Key] = Field(default=[], max_length=20)


class ContextGraphics(In):
    graphics: dict[Key, ContextGraphic] = Field(default={}, max_length=60)
    more: More = {}


class ContextNotes(In):
    text: Annotated[str, StringConstraints(max_length=20_000)] = ""


PROJECT_SECTIONS: dict[str, type[In]] = {
    "brief": ContextBrief,
    "research": ContextResearch,
    "direction": ContextDirection,
    "shots": ContextShots,
    "graphics": ContextGraphics,
    "notes": ContextNotes,
}
ProjectSection = Literal["brief", "research", "direction", "shots", "graphics", "notes"]

# --- a brand's sections ------------------------------------------------------------------------


class BrandIdentity(In):
    colours: dict[Key, Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]] = Field(
        default={}, max_length=30
    )
    fonts: dict[Key, Line] = Field(default={}, max_length=10)
    logo: Words = ""
    mascot: Words = ""
    look: Words = ""
    never: Lines = []
    more: More = {}


class BrandVoice(In):
    narrator: Line = ""
    tone: Words = ""
    languages: Lines = []
    pronunciation: dict[Line, Line] = Field(default={}, max_length=300)
    never: Lines = []
    more: More = {}


class BrandMusic(In):
    allowed: Lines = []
    never: Lines = []
    loudness: Words = ""
    effects: Words = ""
    more: More = {}


class BrandFormat(In):
    name: Line
    slot: Line = ""
    seconds: Annotated[list[float], Field(max_length=2)] = []
    beats: Lines = []
    template: Line = ""
    rules: Lines = []


class BrandStrategy(In):
    goal: Words = ""
    audience: Words = ""
    topics: Lines = []
    formats: dict[Key, BrandFormat] = Field(default={}, max_length=20)
    references: Annotated[
        dict[Line, Words], Field(description="Whose technique to study, and what of it")
    ] = {}
    never: Lines = []
    more: More = {}


class BrandSkill(In):
    """When to load which skill. Only the matching ones are loaded."""

    use_for: Lines = []
    formats: list[Key] = Field(default=[], max_length=20)
    languages: Lines = []
    settings: dict[str, Any] = {}


class BrandSkills(In):
    skills: dict[Key, BrandSkill] = Field(default={}, max_length=60)
    more: More = {}


class BrandQuality(In):
    must_pass: Lines = []
    a_person_checks: Lines = []
    more: More = {}


BRAND_SECTIONS: dict[str, type[In]] = {
    "identity": BrandIdentity,
    "voice": BrandVoice,
    "music": BrandMusic,
    "strategy": BrandStrategy,
    "skills": BrandSkills,
    "quality": BrandQuality,
}
BrandSection = Literal["identity", "voice", "music", "strategy", "skills", "quality"]

# --- requests and answers ----------------------------------------------------------------------


class StudioContextIn(In):
    # The version the change was made from; 0 while there is none.
    base_version: int = Field(ge=0)
    changes: dict[str, Any] = Field(
        description="JSON merge patch of the section: null removes a field or an entry"
    )


class StudioContextSection(Out):
    section: str
    version: int
    body: dict[str, Any]
    task_id: uuid.UUID | None = None
    created_by: uuid.UUID | None
    created_at: datetime


class StudioContextSaved(StudioContextSection):
    # False: nothing was different, no new version.
    created: bool


class StudioContextSize(BaseModel):
    section: str
    version: int
    bytes: int


class StudioContextScene(BaseModel):
    id: str
    name: str
    start: int
    duration: int
    clips: int
    role: str | None = None
    script: str | None = None


class StudioContextClip(BaseModel):
    id: str
    name: str
    track: str
    start: int
    duration: int
    text: str | None = None
    asset_id: str | None = None


class StudioCorrectionOut(Out):
    id: uuid.UUID
    request: str
    how: Literal["rule", "person", "agent"]
    state: Literal["open", "applied", "taken_back"]
    result: str
    scene_id: str | None
    revision: int | None
    task_id: uuid.UUID | None
    created_by: uuid.UUID | None
    created_at: datetime


class StudioCorrectionIn(In):
    request: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    how: Literal["rule", "person", "agent"] = "person"
    state: Literal["open", "applied"] = "applied"
    result: Annotated[str, StringConstraints(max_length=1000)] = ""
    scene_id: Ident | None = None
    # The revision that holds it, when it was saved already.
    revision: int | None = Field(default=None, ge=1)


class StudioCorrectionChangeIn(In):
    state: Literal["open", "applied", "taken_back"]
    result: Annotated[str, StringConstraints(max_length=1000)] | None = None
    revision: int | None = Field(default=None, ge=1)


# --- tasks -------------------------------------------------------------------------------------

TaskStatus = Literal["working", "paused", "done", "failed", "cancelled"]


class StudioStep(In):
    id: Key
    title: Line
    state: Literal["waiting", "working", "done", "skipped", "failed"] = "waiting"
    scene_id: Ident | None = None
    note: Line = ""


Steps = Annotated[list[StudioStep], Field(max_length=60)]


class StudioUsage(In):
    """Of the agent's present session so far, not since the last report. Leave out what you do
    not know: unknown is not 0."""

    input_tokens: int | None = Field(default=None, ge=0, le=10**12)
    output_tokens: int | None = Field(default=None, ge=0, le=10**12)
    cache_read_tokens: int | None = Field(default=None, ge=0, le=10**12)
    cache_write_tokens: int | None = Field(default=None, ge=0, le=10**12)
    cost_usd: float | None = Field(default=None, ge=0, le=100_000)


class StudioUsed(In):
    """All sessions of a task together. A sum may be larger than what one session can report."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None


class StudioTaskIn(In):
    agent: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] = (
        Field(description="Your name, such as Claude Code or Codex")
    )
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    scene_ids: list[Ident] | None = Field(
        default=None, min_length=1, max_length=50,
        description="The only scenes this task may change. Left out: the whole project",
    )  # fmt: skip
    steps: Steps = []


class StudioTaskReportIn(In):
    steps: Steps | None = None
    checkpoint: dict[str, Any] | None = Field(
        default=None,
        description="What a later session needs to go on: decisions, what is done, what is next",
    )
    usage: StudioUsage | None = None


class StudioTaskEndIn(StudioTaskReportIn):
    status: Literal["done", "failed"]
    result: Annotated[str, StringConstraints(max_length=2000)] = ""


class StudioTaskOut(Out):
    id: uuid.UUID
    project_id: str
    agent: str
    goal: str
    status: TaskStatus
    scene_ids: list[str] | None
    steps: list[dict[str, Any]]
    checkpoint: dict[str, Any] | None
    sessions: int
    first_revision: int
    last_revision: int
    edits: int
    # Added up over the sessions; null: nobody reported it.
    usage: StudioUsed
    result: str | None
    created_by: uuid.UUID | None
    stopped_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    seen_at: datetime
    ended_at: datetime | None


class StudioOtherRevision(Out):
    number: int
    note: str
    task_id: uuid.UUID | None
    created_at: datetime


class StudioTaskNews(BaseModel):
    """The task, and what happened meanwhile."""

    task: StudioTaskOut
    # False: a person paused or cancelled it. Stop, and do not try another way.
    go_on: bool
    current_revision: int
    # Revisions by others since the last one this task knew. Read what they changed first.
    by_others: list[StudioOtherRevision]


class StudioContextOut(BaseModel):
    project_id: str
    title: str
    state: Literal["active", "archived"]
    revision: int
    frames: int | None
    fps: float | None
    # A person sent this version back: {revision, note, by, at}.
    changes_asked: dict[str, Any] | None
    approved_revision: int | None
    # What there is, with its size, so that only what is needed has to be read.
    available: list[StudioContextSize]
    brand_available: list[StudioContextSize]
    sections: list[StudioContextSection]
    brand_sections: list[StudioContextSection]
    scenes: list[StudioContextScene]
    clips: list[StudioContextClip]
    corrections: list[StudioCorrectionOut]
    tasks: list[StudioTaskOut]
