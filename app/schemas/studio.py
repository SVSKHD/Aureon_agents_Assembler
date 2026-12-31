"""Request and response bodies of /api/v1/studio (docs/54-studio.md)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.studio.documents import FOLDER, IDENT, MAX_CAPTION, SHA256, check_shape, stable
from app.studio.edits import Edit
from app.studio.patches import Patch, Scope

Capability = Literal["view", "edit", "approve", "publish", "connect"]
AssetId = Annotated[str, StringConstraints(pattern=IDENT)]
PostType = Literal["reel", "image", "carousel", "story", "video", "short", "text"]
JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "needs_review"]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{8,120}$")]


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExpectsApproval(In):
    """The approval the person saw when they started: its id, or null when there was none. When
    another one is active by now the request is refused (409 `approval_changed`) and nothing
    changes. Left out: not checked, and a change ends whatever approval is active."""

    expect_approval: uuid.UUID | None = None


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _no_nul(v: str | None) -> str | None:
    if v is not None and "\x00" in v:
        raise ValueError("text must not contain NUL characters")
    return v


class StudioBrandOut(Out):
    id: str
    name: str
    capabilities: list[Capability]


class StudioGrantIn(In):
    capabilities: list[Capability] = Field(min_length=1, max_length=5)


class StudioGrantOut(Out):
    brand_id: str
    user_id: uuid.UUID
    email: str
    capabilities: list[Capability]
    granted_by: uuid.UUID | None
    created_at: datetime


class StudioImportIn(In):
    folder: str = Field(pattern=FOLDER)
    idempotency_key: IdempotencyKey


class StudioJobOut(Out):
    id: uuid.UUID
    kind: str
    project_id: str | None
    status: JobStatus
    progress: int
    attempts: int
    max_attempts: int
    cancel_requested: bool
    result: dict[str, Any] | None
    error_code: str | None
    error: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class StudioVersionSettings(In):
    # The shorter side in pixels.
    side: int = Field(ge=240, le=2160)
    quality: Literal["high", "standard", "small"] = "standard"
    codec: Literal["h264", "hevc"] = "h264"


class StudioAssetOut(Out):
    id: str
    role: str
    origin: str
    media_type: str
    sha256: str
    bytes: int
    license: str
    attribution: str
    available: bool
    # In the archive: it can be restored.
    archived: bool
    # Same-origin URL with byte ranges; null while archived and once removed.
    url: str | None
    # Size, duration, frame rate and codecs, as FFprobe read them.
    media: dict[str, Any] | None
    # Exports: the picture and sound (a revision's visual_hash) this file shows.
    visual_hash: str | None
    # Proxies: the video this is a small copy of, with the same frame numbers.
    proxy_of: str | None
    # Versions: the finished video this is a copy of, in another size, quality or codec.
    version_of: str | None = None
    version: StudioVersionSettings | None = None


class StudioRevisionSummary(Out):
    number: int
    title: str
    render_required: bool
    content_hash: str
    note: str
    # The AI agent's task that made it (docs/59); null: a person.
    task_id: uuid.UUID | None = None
    created_by: uuid.UUID | None
    created_at: datetime


class StudioRevisionOut(StudioRevisionSummary):
    caption: str
    video_asset_id: str | None
    cover_asset_id: str | None
    visual_hash: str
    timeline_validation: str
    frame_edit: dict[str, Any] | None
    timeline: dict[str, Any] | None


class StudioProjectSummary(Out):
    id: str
    brand_id: str
    title: str
    state: Literal["active", "archived"]
    current_revision: int
    render_required: bool
    native: bool
    video_asset_id: str | None
    cover_asset_id: str | None
    created_at: datetime
    updated_at: datetime


class StudioProjectPage(BaseModel):
    items: list[StudioProjectSummary]
    next_cursor: str | None


class StudioApprovalOut(Out):
    id: uuid.UUID
    project_id: str
    revision: int
    status: Literal["active", "invalidated", "withdrawn"]
    artifact: dict[str, Any]
    artifact_hash: str
    approved_by: uuid.UUID | None
    approved_at: datetime
    ended_by: uuid.UUID | None
    ended_at: datetime | None
    ended_reason: str | None


class StudioLabels(In):
    """What a post is about, for comparing posts. Any words, used the same way every time."""

    topic: str | None = Field(default=None, min_length=1, max_length=80)
    format: str | None = Field(default=None, min_length=1, max_length=80)
    # The kind of opening, e.g. question, mistake, number.
    hook: str | None = Field(default=None, min_length=1, max_length=80)

    _text = field_validator("topic", "format", "hook")(_no_nul)


class StudioProjectCampaign(BaseModel):
    """The content of a production folder outside Studio that this project follows."""

    content_id: uuid.UUID
    source: str
    path: str
    stage: str | None
    scheduled_at: datetime | None
    # The project shows the campaign's present video.
    current: bool
    # A newer video of the campaign, among the project's files, that a person has to decide about.
    waiting_asset_id: str | None


class StudioCampaignVersionIn(ExpectsApproval):
    base_revision: int = Field(ge=1)


class StudioProjectOut(StudioProjectSummary):
    labels: StudioLabels
    # Null: it follows no campaign.
    campaign: StudioProjectCampaign | None = None
    # Why it cannot be archived: approved, posts_open, campaign, work_running. Empty: it can.
    in_use: list[str] = Field(default_factory=list)
    caption: str
    content_hash: str
    assets: list[StudioAssetOut]
    approval: StudioApprovalOut | None


class StudioRevisionIn(ExpectsApproval):
    base_revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    caption: str | None = Field(default=None, max_length=MAX_CAPTION)
    # Send null to remove the cover; leave it out to keep it.
    cover_asset_id: AssetId | None = None
    timeline: dict[str, Any] | None = None
    note: str = Field(default="", max_length=300)

    _text = field_validator("title", "caption", "note")(_no_nul)


class StudioDestinationIn(In):
    account_id: uuid.UUID
    post_type: PostType
    # Left out = the revision's own title and caption. Whatever applies is what gets approved.
    title: str | None = Field(default=None, max_length=200)
    caption: str | None = Field(default=None, max_length=MAX_CAPTION)
    media_asset_ids: list[AssetId] = Field(default_factory=list, max_length=20)
    options: dict[str, str | bool | int] = Field(default_factory=dict, max_length=20)

    _text = field_validator("title", "caption")(_no_nul)


class StudioApprovalIn(ExpectsApproval):
    revision: int = Field(ge=1)
    # The export of this revision; left out when the original video is unchanged.
    video_asset_id: AssetId | None = None
    destinations: list[StudioDestinationIn] = Field(min_length=1, max_length=20)
    # Approve although a check says `fail`. It is noted in the audit log.
    accept_failed_checks: bool = False


class StudioAccountOut(Out):
    id: uuid.UUID
    platform: Literal["instagram", "youtube", "threads"]
    external_id: str
    username: str
    status: Literal["connected", "needs_reconnect", "disconnected"]
    scopes: list[str]
    token_expires_at: datetime | None
    last_error_code: str | None
    connected_at: datetime


class StudioPublishingStatus(BaseModel):
    enabled: bool
    platforms: dict[Literal["instagram", "threads", "youtube"], bool]
    # A post is sent within this time after its slot, or not at all.
    max_late_minutes: int


class StudioPlatformSetup(BaseModel):
    platform: Literal["instagram", "threads", "youtube"]
    ready: bool
    # Names of settings, never their values.
    missing: list[str]
    # Register exactly this address with the platform's app; null until the base URL is set.
    callback_url: str | None
    scopes: list[str]


class StudioPublishingSetup(BaseModel):
    enabled: bool
    settings_key: bool
    platforms: list[StudioPlatformSetup]


class StudioAccountCheckOut(BaseModel):
    """The platform was asked; nothing was posted. `ok` false names the reason in `code`."""

    ok: bool
    code: str | None
    message: str
    username: str | None
    # The platform's own posting limit for 24 hours; null when it does not tell.
    quota_used: int | None
    quota_total: int | None
    account: StudioAccountOut


class StudioConnectIn(In):
    platform: Literal["instagram", "threads", "youtube"]


class StudioConnectOut(BaseModel):
    authorize_url: str
    expires_in: int


class StudioCompleteOut(BaseModel):
    account: StudioAccountOut
    reconnected: bool


class StudioDisconnectOut(BaseModel):
    account: StudioAccountOut
    # Waiting posts that were cancelled with it.
    cancelled: list[uuid.UUID]


class StudioSlotIn(In):
    account_id: uuid.UUID
    publish_at: datetime


class StudioScheduleIn(In):
    approval_id: uuid.UUID
    slots: list[StudioSlotIn] = Field(min_length=1, max_length=20)
    idempotency_key: IdempotencyKey


class StudioRescheduleIn(In):
    publish_at: datetime


class StudioResolveIn(In):
    outcome: Literal["published", "not_posted"]
    # The post you found; needed for "published" only.
    post_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")

    @model_validator(mode="after")
    def _post_id(self) -> StudioResolveIn:
        if (self.outcome == "published") != (self.post_id is not None):
            raise ValueError("post_id is needed for 'published' and only for it")
        return self


PublicationStatus = Literal[
    "scheduled", "processing", "publishing", "published", "failed", "missed", "needs_review",
    "cancelled",
]  # fmt: skip


class StudioPublicationOut(Out):
    id: uuid.UUID
    project_id: str
    approval_id: uuid.UUID
    account_id: uuid.UUID
    platform: Literal["instagram", "threads", "youtube"]
    post_type: PostType
    title: str
    status: PublicationStatus
    publish_at: datetime
    expires_at: datetime
    attempts: int
    published_at: datetime | None
    # Null on a published post whose id the platform did not return.
    post_id: str | None
    permalink: str | None
    error_code: str | None
    error: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class StudioPublicationEventOut(Out):
    event: str
    # Null = the worker.
    actor: uuid.UUID | None
    details: dict[str, Any]
    created_at: datetime


class StudioPublicationWithEvents(StudioPublicationOut):
    events: list[StudioPublicationEventOut]


# --- editor -----------------------------------------------------------------------------------


class StudioEditsIn(ExpectsApproval):
    base_revision: int = Field(ge=1)
    # Applied in this order, all or none.
    edits: list[Edit] = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=300)
    # The wish this answers, in the person's words. Kept with the project's corrections.
    correction: str = Field(default="", max_length=1000)

    _text = field_validator("note", "correction")(_no_nul)


class StudioPatchesIn(ExpectsApproval):
    """The editor's own operations: split, trim, insert or remove frames, and the rest. They keep
    time together where `edits` only sets fields."""

    base_revision: int = Field(ge=1)
    # Applied in this order, all or none.
    patches: list[Patch] = Field(min_length=1, max_length=200)
    # What they may touch; anything else is refused. Empty: the whole project.
    scope: Scope = Scope()
    note: str = Field(default="", max_length=300)
    # The wish this answers, in the person's words. Kept with the project's corrections.
    correction: str = Field(default="", max_length=1000)

    _text = field_validator("note", "correction")(_no_nul)


class StudioCutIn(ExpectsApproval):
    base_revision: int = Field(ge=1)
    # Source frames that stay, in playing order; the end is not included. The whole video
    # restores the original.
    segments: list[tuple[int, int]] = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=300)

    _text = field_validator("note")(_no_nul)


class StudioEditOut(BaseModel):
    revision: StudioRevisionSummary
    # False when nothing changed: the revision is the current one.
    created: bool
    # Parts whose picture or sound is no longer the one of the base revision.
    changed_parts: list[str]


class StudioPatchOut(StudioEditOut):
    # IDs that the patches made, in timeline order.
    new_scenes: list[str]
    new_clips: list[str]


class StudioPatchPreviewOut(BaseModel):
    """What the patches would change. Nothing was saved."""

    ok: bool
    problem: str | None
    problem_code: str | None
    changed_parts: list[str]
    kept_parts: list[str]
    frames: int | None


class StudioProjectNewIn(In):
    """Either a title and a format, or the whole timeline of a project made in the browser."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    fps: int = Field(default=30, ge=1, le=120)
    aspect: Literal["9:16", "4:5", "1:1", "16:9"] = "9:16"
    brief: str = Field(default="", max_length=10_000)
    timeline: dict[str, Any] | None = None

    _text = field_validator("title", "brief")(_no_nul)

    @model_validator(mode="after")
    def _one(self) -> StudioProjectNewIn:
        if (self.title is None) == (self.timeline is None):
            raise ValueError("give a title or a timeline")
        return self


class StudioProjectNewOut(BaseModel):
    project_id: str
    revision: StudioRevisionSummary
    # False when this very project was created before.
    created: bool


class StudioOutlineComposition(BaseModel):
    id: str
    name: str
    duration: int
    clips: int


class StudioOutlineScene(BaseModel):
    id: str
    name: str
    start: int
    duration: int
    transition: dict[str, Any] | None
    clips: int
    # Schema 5: role in the story, script, sources, notes, lock.
    meta: dict[str, Any] | None = None


class StudioOutlineOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    revision: int
    schema_version: int
    fps: float
    width: int
    height: int
    frames: int
    scenes: list[StudioOutlineScene]
    tracks: list[dict[str, Any]]
    clips_without_scene: int
    compositions: list[StudioOutlineComposition] = []


class StudioClipsOut(BaseModel):
    total: int
    items: list[dict[str, Any]]


class StudioPartOut(BaseModel):
    id: str
    kind: Literal["picture", "sound"]
    # Changes exactly when this part has to be made again.
    key: str
    frames: int
    scene_id: str | None
    ready: bool
    # Native scenes and sound. drawable: Studio makes this part itself when it renders; null = not
    # a native part. unsupported: what stands in the way (docs/54).
    drawable: bool | None = None
    unsupported: list[str] = []


class StudioRenderPlanOut(BaseModel):
    revision: int
    # original: the imported video is the export. cut: Studio renders. native: the editor's
    # compositor delivers the parts that are not ready.
    mode: Literal["original", "cut", "native"]
    visual_hash: str
    fps: str | None
    width: int | None
    height: int | None
    frames: int
    parts: list[StudioPartOut]
    # The version of the editor's drawing code that drew `export`, or without one would draw it now.
    # null = nothing is drawn here, or not known. An editor with another version may show small
    # differences between its preview and the export.
    compositor: str | None = None
    # The finished video of exactly this picture and sound.
    export: StudioAssetOut | None


class StudioRenderIn(In):
    revision: int = Field(ge=1)
    idempotency_key: IdempotencyKey


class StudioRenderOut(BaseModel):
    # Set when nothing has to be rendered.
    export: StudioAssetOut | None
    job: StudioJobOut | None


class StudioPartIn(In):
    revision: int = Field(ge=1)
    part: str = Field(min_length=1, max_length=140)
    # The key the plan showed; an edit made meanwhile refuses the delivery.
    key: str = Field(pattern=SHA256)
    asset_id: AssetId


class StudioVersionIn(In):
    asset_id: AssetId
    # Left out: the size of the video. A video is never made larger.
    side: Literal[480, 720, 1080, 1440, 2160] | None = None
    quality: Literal["high", "standard", "small"] = "standard"
    codec: Literal["h264", "hevc"] = "h264"


class StudioProxyIn(In):
    asset_id: AssetId


class StudioStripOut(Out):
    """Small pictures in one JPEG, row by row: picture n shows the second n * every."""

    url: str
    ready: bool
    every: float
    tiles: int
    columns: int
    rows: int
    tile_width: int
    tile_height: int


class StudioWaveOut(Out):
    """One byte for each step of time: its loudest sample, 0..255."""

    url: str
    ready: bool
    points: int
    points_per_second: int


class StudioOverviewOut(Out):
    # False: a part is not made yet, or was removed to save space. `POST .../overviews` makes it.
    ready: bool
    strip: StudioStripOut | None
    wave: StudioWaveOut | None


UploadRole = Literal[
    "cover", "image", "scene", "narration", "music", "sound_effect", "caption", "source", "other"
]


class _FileIn(In):
    role: UploadRole
    sha256: str | None = Field(default=None, pattern=SHA256)
    license: str = Field(default="", max_length=500)
    attribution: str = Field(default="", max_length=500)

    _text = field_validator("license", "attribution")(_no_nul)


class StudioUploadIn(_FileIn):
    filename: str = Field(pattern=r"^[^/\\\x00]{1,200}$")
    bytes: int = Field(ge=1)
    # Pieces of `max_piece_bytes` in any order, up to `parallel` at once. Without it: one after
    # another, each at `offset`.
    pieces: bool = False


class StudioUploadDone(BaseModel):
    # The whole file's SHA-256 when it was computed while the pieces were sent.
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class StudioUploadOut(BaseModel):
    id: str
    # The next byte to send. With `pieces`: every byte before it has arrived.
    offset: int
    bytes: int
    max_piece_bytes: int
    pieces: bool = False
    parallel: int = 1
    # Bytes that arrived, and the offsets of the pieces still to send (with `pieces`).
    received: int = 0
    missing: list[int] = []


class StudioAssetIn(_FileIn):
    """A file that is already in the project's folder on the media disk."""

    asset_id: AssetId
    path: str = Field(min_length=1, max_length=500)


# --- creative work (AI) ----------------------------------------------------------------------


class StudioVoice(In):
    """A narrator, as the voice service names it."""

    provider: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    voice_id: str = Field(min_length=1, max_length=120)
    name: str = Field(default="", max_length=80)
    language: str = Field(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")

    _text = field_validator("voice_id", "name")(_no_nul)


class StudioVoiceIn(In):
    voice: StudioVoice | None


class StudioVoiceOut(BaseModel):
    voice: StudioVoice | None


class StudioSegmentIn(In):
    id: AssetId
    text: str = Field(min_length=1, max_length=5000)
    # Left out: the brand's voice.
    voice: StudioVoice | None = None

    _text = field_validator("text")(_no_nul)


class StudioNarrationIn(In):
    segments: list[StudioSegmentIn] = Field(min_length=1, max_length=100)


class StudioSegmentOut(BaseModel):
    id: str
    text: str
    voice: StudioVoice
    # The sound file that speaks exactly this text with this voice; null = still to be made.
    asset_id: str | None
    seconds: float | None
    # What a voice service would count for it; its own count decides what it costs.
    characters: int


class StudioNarrationOut(BaseModel):
    segments: list[StudioSegmentOut]
    # Of the segments that no file speaks yet: all that would have to be bought.
    missing_characters: int


class StudioSpokenIn(In):
    """Says that a narration file of the project speaks this segment."""

    asset_id: AssetId
    segment: StudioSegmentIn


class StudioImagesIn(In):
    prompt: str = Field(min_length=3, max_length=20_000)
    reason: str = Field(min_length=3, max_length=300)
    count: int = Field(default=1, ge=1, le=4)
    size: str = Field(default="1024x1536", pattern=r"^[1-9][0-9]{2,3}x[1-9][0-9]{2,3}$")
    quality: Literal["low", "medium", "high"] = "medium"
    background: Literal["auto", "opaque", "transparent"] = "auto"
    role: Literal["image", "cover", "scene"] = "image"
    # Pictures of the project to work from.
    asset_ids: list[AssetId] = Field(default_factory=list, max_length=8)
    model: str | None = Field(default=None, max_length=64)
    # The same request returns the pictures it made before; true buys a new variation.
    again: bool = False
    idempotency_key: IdempotencyKey

    _text = field_validator("prompt", "reason")(_no_nul)

    @field_validator("size")
    @classmethod
    def _size(cls, v: str) -> str:
        w, h = map(int, v.split("x"))
        if (
            w % 16 or h % 16 or max(w, h) > 3840 or not 1 / 3 <= w / h <= 3
            or not 655_360 <= w * h <= 8_294_400
        ):  # fmt: skip
            raise ValueError("multiples of 16, at most 3840, ratio 1:3 to 3:1, 0.66 to 8.3 MP")
        return v


class StudioImagesStatus(BaseModel):
    enabled: bool
    models: list[str]
    max_usd_each: Decimal
    budget_usd: Decimal
    # All brands together, this month (IST).
    used_usd: Decimal


class StudioCreativeIn(In):
    # project: a new project. parts: the scenes and sound an export misses. narration: the
    # segments nobody has spoken yet. files: anything else.
    kind: Literal["project", "parts", "files", "narration"]
    project_id: AssetId | None = None
    instructions: str = Field(min_length=10, max_length=20_000)
    # Why this needs a model. Kept with the cost.
    reason: str = Field(min_length=3, max_length=300)
    asset_ids: list[AssetId] = Field(default_factory=list, max_length=100)
    # For "parts": ids from the render plan; empty = every missing one.
    parts: list[str] = Field(default_factory=list, max_length=200)
    # For "narration": the whole script; only missing segments are made.
    segments: list[StudioSegmentIn] = Field(default_factory=list, max_length=100)
    model: str | None = Field(default=None, max_length=64)
    max_turns: int | None = Field(default=None, ge=1)
    max_minutes: int | None = Field(default=None, ge=1)
    # The most this job may cost. Reserved until its real cost is known.
    max_usd: Decimal = Field(gt=0, max_digits=8, decimal_places=2)
    idempotency_key: IdempotencyKey

    _text = field_validator("instructions", "reason")(_no_nul)

    @model_validator(mode="after")
    def _segments(self) -> StudioCreativeIn:
        if (self.kind == "narration") != bool(self.segments):
            raise ValueError("segments belong to kind narration, and it needs them")
        return self


class StudioCreativeActivity(BaseModel):
    """Counted while the job runs. Tokens include what was read from the cache."""

    turns: int
    tools: int
    last_tool: str | None
    input_tokens: int
    output_tokens: int


class StudioCreativeRunner(BaseModel):
    # offline: it has not been seen for a minute; a job would wait and then end without cost.
    state: Literal["offline", "idle", "busy"]
    seen_at: datetime | None
    claude_version: str | None
    mcp_servers: list[str]


class StudioCreativeRunOut(Out):
    id: uuid.UUID
    job_id: uuid.UUID
    project_id: str | None
    kind: Literal["project", "parts", "files", "narration", "image"]
    reason: str
    model: str
    max_turns: int
    max_seconds: int
    max_cost_usd: Decimal
    state: Literal["reserved", "started", "ended"]
    outcome: Literal["ok", "error", "unknown", "not_run"] | None
    # Null = not reported by the provider; the maximum counts then.
    cost_usd: Decimal | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    response_model: str | None
    activity: StudioCreativeActivity | None
    error: str | None
    requested_by: uuid.UUID | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None


class StudioCreativeStartedOut(BaseModel):
    run: StudioCreativeRunOut
    job: StudioJobOut


class StudioCreativeStatusOut(BaseModel):
    enabled: bool
    runner: StudioCreativeRunner
    texts_enabled: bool
    models: list[str]
    max_turns: int
    max_minutes: int
    max_usd: Decimal
    brand_budget_usd: Decimal
    # Used or reserved this month (IST), for this brand.
    brand_used_usd: Decimal
    # What one new job can get now, within the brand's and the common budget.
    available_usd: Decimal
    images: StudioImagesStatus
    # A voice service is connected, so kind "narration" can be started.
    narration_enabled: bool


class StudioTextsIn(In):
    revision: int = Field(ge=1)
    instructions: str = Field(min_length=3, max_length=2000)
    platform: Literal["instagram", "threads", "youtube"]
    count: int = Field(default=3, ge=1, le=5)

    _text = field_validator("instructions")(_no_nul)


class StudioProposalIn(In):
    revision: int = Field(ge=1)
    # The scene to change; null = the clips that belong to no scene (music, logo).
    scene_id: str | None = Field(max_length=120)
    # Only these clips of it, and no new ones.
    clip_ids: list[Annotated[str, Field(max_length=120)]] = Field(default=[], max_length=200)
    # Only what is seen from the first to before the second frame, counted from the scene's start.
    frames: (
        Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=2, max_length=2)] | None
    ) = None
    instructions: str = Field(min_length=3, max_length=2000)

    _text = field_validator("instructions")(_no_nul)

    @field_validator("frames")
    @classmethod
    def _in_order(cls, v: list[int] | None) -> list[int] | None:
        if v is not None and v[0] >= v[1]:
            raise ValueError("the second frame must come after the first")
        return v


class StudioProposalEstimateOut(BaseModel):
    model: str
    # Counted generously from the length of the text; the answer names the real numbers.
    input_tokens: int
    max_output_tokens: int
    # The most this answer can cost. Nothing was asked and nothing was spent.
    max_cost_usd: Decimal


class StudioProposalOut(BaseModel):
    # Nothing is saved. To accept, send these edits to .../edits with this base revision.
    base_revision: int
    summary: str
    edits: list[Edit]
    # What the wish needs that the project does not have; make or upload it first.
    new_media: str | None
    # Parts that change, and parts that stay as they are. The render plan says which exist.
    changed_parts: list[str]
    kept_parts: list[str]
    frames_before: int
    frames_after: int
    model: str
    cost_usd: Decimal
    # What Claude read (with what it had kept from before) and what it wrote.
    input_tokens: int
    output_tokens: int


class StudioTextOut(BaseModel):
    title: str
    caption: str


class StudioTextsOut(BaseModel):
    items: list[StudioTextOut]
    model: str


# --- calendar, insights, weekly reports ----------------------------------------------------------

PlatformName = Literal["instagram", "threads", "youtube"]
Number = int | float


class StudioSlot(Out):
    """A weekly posting time in IST."""

    platform: PlatformName
    weekday: int = Field(ge=0, le=6, description="0 = Monday")
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="HH:MM, Asia/Kolkata")


class StudioSlotsIn(In):
    slots: list[StudioSlot] = Field(max_length=100)


class StudioSlotsOut(BaseModel):
    timezone: str
    slots: list[StudioSlot]


class StudioCalendarPost(BaseModel):
    id: uuid.UUID
    brand_id: str
    project_id: str
    platform: PlatformName
    username: str
    post_type: PostType
    title: str
    status: PublicationStatus
    at: datetime
    published_at: datetime | None
    permalink: str | None


class StudioFreeSlot(BaseModel):
    brand_id: str
    platform: PlatformName
    at: datetime


class StudioPlannedDraft(BaseModel):
    """A content rule will ask for a draft then. It is not a post."""

    brand_id: str
    rule_id: uuid.UUID
    name: str
    at: datetime


ExternalPostState = Literal[
    "waiting", "sending", "uploaded", "scheduled", "confirming", "published", "failed", "missed",
    "unverified",
]  # fmt: skip
ProductionStage = Literal[
    "planned", "approved", "queued", "rendering", "retry", "completed", "scheduled", "published",
    "replaced",
]  # fmt: skip


class StudioExternalPost(BaseModel):
    """A post that another program outside Studio plans and sends. Studio only shows it."""

    content_id: uuid.UUID
    brand_id: str
    # The production folder's name in the settings.
    source: str
    platform: PlatformName
    title: str
    state: ExternalPostState
    stage: ProductionStage | None
    at: datetime
    published_at: datetime | None
    permalink: str | None
    note: str | None
    # Null: there is no cover picture (yet).
    cover_path: str | None
    video_path: str | None


LifecycleStage = Literal[
    "draft", "rendering", "checking", "waiting", "changes_requested", "approved", "scheduled",
    "publishing", "published", "partly_published", "failed", "unconfirmed", "archived",
]  # fmt: skip


class StudioLifecyclePlace(BaseModel):
    platform: PlatformName
    # Null: a program outside Studio posts it, with its own account.
    account_id: uuid.UUID | None
    # unconfirmed: sent, but not seen online. Look at the account before anything is sent again.
    state: Literal["scheduled", "publishing", "published", "failed", "unconfirmed"]
    at: datetime | None
    published_at: datetime | None
    url: str | None
    note: str | None


class StudioLifecycleItem(Out):
    """One video of a brand and how far it is, whoever makes and posts it."""

    title: str
    stage: LifecycleStage
    # outside: another program plans and posts it. Studio shows it and changes nothing there.
    managed: Literal["studio", "outside"]
    project_id: str | None
    content_id: uuid.UUID | None
    revision: int | None
    approved_revision: int | None
    # The next post; of a published video the last one.
    at: datetime | None
    updated_at: datetime | None
    production: ProductionStage | None
    # edited: changed in Studio since it was posted, or since its own program finished it (that
    # program goes on with its own video and texts). newer_video: that program made another video.
    changed: Literal["edited", "newer_video"] | None
    # What a person asked to be changed.
    note: str | None
    destinations: list[StudioLifecyclePlace]
    video_asset_id: str | None
    cover_asset_id: str | None
    # For .../content/{id}/file.
    video_path: str | None
    cover_path: str | None


class StudioLifecycleOut(BaseModel):
    # How many videos are at each stage, whatever is asked for.
    counts: dict[LifecycleStage, int]
    total: int
    items: list[StudioLifecycleItem]


class StudioChangesIn(In):
    revision: int = Field(ge=1)
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

    _text = field_validator("note")(_no_nul)


class StudioCalendarOut(BaseModel):
    start: date
    end: date
    timezone: str
    posts: list[StudioCalendarPost]
    # Posts that programs outside Studio are in charge of. Not to be moved here.
    external: list[StudioExternalPost]
    free_slots: list[StudioFreeSlot]
    # Empty while content rules are switched off.
    planned_drafts: list[StudioPlannedDraft]


class StudioPostReading(Out):
    observed_at: datetime
    # Only what the platform returned; app/studio/platforms/insights.py lists the names.
    metrics: dict[str, Number]


class StudioPostInsightsOut(BaseModel):
    publication_id: uuid.UUID
    readings: list[StudioPostReading]
    next_read_at: datetime | None
    failures: int
    error: str | None


class StudioFollowerPoint(BaseModel):
    day: date
    followers: int


class StudioAccountInsightsOut(BaseModel):
    account_id: uuid.UUID
    # Empty for YouTube, which only publishes a rounded count.
    followers: list[StudioFollowerPoint]
    error: str | None


class StudioTotal(BaseModel):
    """`known` leaves out `posts_unknown` posts; null when no post is known."""

    known: Number | None
    posts_known: int
    posts_unknown: int


class StudioPlatformWeek(BaseModel):
    platform: PlatformName
    posts: int
    new_posts: int
    views: StudioTotal
    interactions: StudioTotal
    watch_minutes: StudioTotal


class StudioAccountWeek(BaseModel):
    account_id: uuid.UUID
    platform: PlatformName
    username: str
    status: str
    error: str | None
    views: Number | None
    reach: Number | None
    interactions: Number | None
    watch_minutes: Number | None
    followers_before: int | None
    followers_after: int | None
    follower_growth: int | None
    observed_at: datetime | None


class StudioEngagement(BaseModel):
    percent: float
    of: Literal["reach", "views"]


class StudioMeasure(BaseModel):
    name: str
    value: Number
    # Null: the platform does not state the unit.
    unit: Literal["seconds", "percent"] | None
    note: str | None


class StudioPostWeek(BaseModel):
    publication_id: uuid.UUID
    project_id: str
    account_id: uuid.UUID
    platform: PlatformName
    post_type: PostType
    title: str
    permalink: str | None
    published_at: datetime
    new: bool
    observed_at: datetime | None
    # False: the last reading is too old to cover the whole week.
    covers_week: bool
    # The change within the week per metric; null = not known.
    week: dict[str, Number | None]
    # Since publication, not for the week.
    engagement: StudioEngagement | None
    measures: list[StudioMeasure]


class StudioRecommendation(BaseModel):
    code: Literal[
        "reconnect", "unsent", "free_slots", "post_type", "time_of_day", "follow_up", "topic",
        "format", "hook", "weak_opening", "weak_post",
    ]  # fmt: skip
    text: str
    evidence: dict[str, Any]


class StudioCompared(BaseModel):
    value: str
    posts: int
    # Posts with a reading at seven days; the others are unknown, not 0.
    posts_known: int
    median_views: Number | None
    enough: bool


class StudioComparison(BaseModel):
    """Views at seven days for each value of one property, within one account and post type."""

    platform: PlatformName
    # Null: posts published outside Studio.
    account_id: uuid.UUID | None
    post_type: str
    facet: Literal["topic", "format", "hook", "time_of_day", "weekday"]
    values: list[StudioCompared]
    # False: fewer than two values have enough posts, so nothing follows from it yet.
    comparable: bool


class _Named(BaseModel):
    # One of the two is set: a post by Studio, or one that a content scan found.
    publication_id: uuid.UUID | None
    content_id: uuid.UUID | None
    title: str
    permalink: str | None
    published_at: datetime


class StudioRanked(_Named):
    platform: PlatformName
    post_type: str
    # Until the end of the week; a post from its last days had less time.
    views: Number
    days_online: float
    median_of_the_others: Number | None
    ratio: float | None


class StudioOpening(_Named):
    value: Number | None
    weak: bool


class StudioHooks(BaseModel):
    """How well openings held people. Instagram: the share of views skipped within 3 seconds, an
    estimate of its own. YouTube: how much of the video was watched on average."""

    platform: PlatformName
    measure: Literal["ig_skip_rate", "average_view_percent"]
    better: Literal["lower", "higher"]
    # Of the last eight weeks; null with too few posts.
    median: Number | None
    posts_known: int
    posts_unknown: int
    posts: list[StudioOpening]


class StudioReportSummary(Out):
    week_start: date
    final: bool
    updated_at: datetime


class StudioReportOut(StudioReportSummary):
    week_end: date
    timezone: str
    platforms: list[StudioPlatformWeek]
    accounts: list[StudioAccountWeek]
    posts: list[StudioPostWeek]
    # Published this week outside Studio and found by a content scan; not in `posts`.
    posts_elsewhere: int = 0
    # Of the posts published this week. Empty with fewer than two known results on a platform.
    best: list[StudioRanked] = []
    weakest: list[StudioRanked] = []
    hooks: list[StudioHooks] = []
    comparisons: list[StudioComparison] = []
    recommendations: list[StudioRecommendation]
    notes: list[str]


# --- content plan --------------------------------------------------------------------------------


class StudioRuleIn(In):
    name: str = Field(min_length=1, max_length=120)
    instructions: str = Field(min_length=10, max_length=10_000)
    # 0 = Monday.
    weekdays: list[Annotated[int, Field(ge=0, le=6)]] = Field(min_length=1, max_length=7)
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="HH:MM, Asia/Kolkata")
    # The last day it runs; at most 92 days ahead.
    ends_on: date
    model: str | None = Field(default=None, max_length=64)
    # The most one draft may cost.
    max_usd: Decimal = Field(gt=0, max_digits=8, decimal_places=2)
    enabled: bool = False

    _text = field_validator("name", "instructions")(_no_nul)

    def values_for_rule(self) -> dict[str, Any]:
        out = self.model_dump(exclude={"time", "weekdays"})
        return {**out, "weekdays": sorted(set(self.weekdays)),
                "local_time": time.fromisoformat(self.time)}  # fmt: skip


class StudioRuleOut(BaseModel):
    id: uuid.UUID
    name: str
    instructions: str
    weekdays: list[int]
    time: str
    ends_on: date
    model: str | None
    max_usd: Decimal
    enabled: bool
    authorized_by: uuid.UUID | None
    last_day: date | None
    last_job_id: uuid.UUID | None
    # Why no draft was started on `last_day`.
    last_error: str | None
    updated_at: datetime


class StudioRulesOut(BaseModel):
    # False: this server starts no draft by itself.
    enabled: bool
    rules: list[StudioRuleOut]


class StudioQueueIn(In):
    approval_id: uuid.UUID
    account_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)
    idempotency_key: IdempotencyKey


# --- content performance -------------------------------------------------------------------------


class StudioPerformancePost(BaseModel):
    # Null, as the next two, only for a post found by a content scan (`discovered=true`).
    publication_id: uuid.UUID | None
    content_id: uuid.UUID | None
    project_id: str | None
    account_id: uuid.UUID | None
    platform: Literal["instagram", "youtube", "threads"]
    post_type: str
    title: str
    permalink: str | None
    published_at: datetime
    # Views at an age of 1, 3, 7 and 28 days. Null: no reading near that age.
    views: dict[Literal["1", "3", "7", "28"], Number | None]
    engagement: StudioEngagement | None
    # Views at 7 days divided by the median of `peers` other posts of this account and type.
    index: float | None
    peers: int
    facts: dict[str, str]


class StudioPattern(BaseModel):
    """Posts with this value did better than the account's other posts of the same type."""

    platform: Literal["instagram", "youtube", "threads"]
    account_id: uuid.UUID | None
    post_type: str
    facet: Literal[
        "weekday", "time_of_day", "length", "caption_length", "hashtags", "question_in_title",
        "cover", "topic", "format", "hook",
    ]  # fmt: skip
    value: str
    ratio: float
    # Share of direct comparisons that the better group won.
    wins: float
    posts: int
    other_posts: int
    median_views: Number
    other_median_views: Number


class StudioReuse(BaseModel):
    publication_id: uuid.UUID
    project_id: str
    title: str
    platform: Literal["instagram", "youtube", "threads"]
    index: float
    missing_platforms: list[Literal["instagram", "youtube", "threads"]]


class StudioPerformanceOut(BaseModel):
    days: int
    timezone: str
    # True: only the newest posts of the period were looked at.
    truncated: bool
    posts_total: int
    posts_too_young: int
    posts_known: int
    posts_unknown: int
    posts_rated: int
    best: list[StudioPerformancePost]
    weakest: list[StudioPerformancePost]
    patterns: list[StudioPattern]
    comparisons: list[StudioComparison]
    reuse: list[StudioReuse]
    notes: list[str]


# --- retention -----------------------------------------------------------------------------------


class StudioRetentionIn(In):
    # Null: videos are archived only when a person asks.
    days: int | None = Field(ge=7, le=3650)


class StudioRetentionOut(BaseModel):
    days: int | None
    quarantine_days: int
    # False: nothing is archived or deleted by itself on this server.
    enabled: bool


class StudioKeepIn(In):
    keep: bool


class StudioMediaJobIn(In):
    idempotency_key: IdempotencyKey


class StudioMediaState(BaseModel):
    """The large videos of a project: the original, exports and proxies."""

    keep: bool
    can_archive: bool
    # Why not: kept, not_published, posts_open, edited_since, work_running, campaign (a production
    # folder outside Studio still uses the video), nothing_to_archive.
    reasons: list[str]
    files: int
    bytes: int
    archived_files: int
    archived_bytes: int
    deleted_files: int
    # What will happen by itself, if nothing changes.
    archive_at: datetime | None
    delete_at: datetime | None
    # Why nothing is deleted even then: no_backup, no_copy, no_restore_test.
    delete_blocked: str | None


class StudioBackupOut(BaseModel):
    """The brand's media on the backup disk, as far as the last jobs know."""

    configured: bool
    files: int
    bytes: int
    copied_files: int
    copied_bytes: int
    damaged_copies: int
    oldest_check_at: datetime | None
    last_copy_at: datetime | None
    last_restore_test_at: datetime | None
    last_job_id: uuid.UUID | None
    last_error: str | None


class StudioBackupIn(In):
    # restore: bring back missing or damaged files; with a project also those retention deleted.
    action: Literal["copy", "test", "restore"]
    project_id: AssetId | None = None
    idempotency_key: IdempotencyKey

    @model_validator(mode="after")
    def _project(self) -> StudioBackupIn:
        if self.project_id is not None and self.action != "restore":
            raise ValueError("project_id is for 'restore' only")
        return self


# --- library ----------------------------------------------------------------------------------

StudioLibraryKind = Literal[
    "footage", "image", "logo", "music", "sound_effect", "model", "blender", "motion", "other",
    "template",
]  # fmt: skip
StudioRights = Literal["own", "licensed", "royalty_free", "public_domain", "cc_by", "generated"]
LibraryName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LibraryTags = Annotated[
    list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]],
    Field(max_length=20),
]


class StudioLibraryIn(In):
    project_id: str = Field(pattern=IDENT)
    asset_id: AssetId
    kind: Literal[
        "footage", "image", "logo", "music", "sound_effect", "model", "blender", "motion", "other"
    ]
    name: LibraryName
    tags: LibraryTags = []
    # What allows its use. `license` and `attribution` left out: those of the asset.
    rights: StudioRights
    license: str = Field(default="", max_length=500)
    attribution: str = Field(default="", max_length=500)
    license_expires: date | None = None
    # A rendered animation: the item with its .blend file or script, and the settings used.
    source_id: uuid.UUID | None = None
    recipe: dict[str, Any] | None = Field(default=None, min_length=1, max_length=100)

    _text = field_validator("name", "license", "attribution")(_no_nul)

    @field_validator("recipe")
    @classmethod
    def _small(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return _recipe(v)


def _recipe(v: dict[str, Any] | None) -> dict[str, Any] | None:
    if v is not None:
        check_shape(v)
        if len(stable(v)) > 20_000:
            raise ValueError("at most 20,000 characters")
    return v


class StudioLibraryPatch(In):
    name: LibraryName = ""
    tags: LibraryTags = []
    rights: StudioRights = "own"
    license: str = Field(default="", max_length=500)
    attribution: str = Field(default="", max_length=500)
    license_expires: date | None = None
    shared: bool = False
    retired: bool = False

    _text = field_validator("name", "license", "attribution")(_no_nul)


class StudioLookupIn(In):
    # One of the two.
    sha256: str | None = Field(default=None, pattern=SHA256)
    recipe: dict[str, Any] | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def _one(self) -> StudioLookupIn:
        if (self.sha256 is None) == (self.recipe is None):
            raise ValueError("give sha256 or recipe")
        _recipe(self.recipe)
        return self


class StudioLibraryItemOut(BaseModel):
    id: uuid.UUID
    # The brand it belongs to; `own` = this one, which may change it.
    brand_id: str
    own: bool
    kind: StudioLibraryKind
    name: str
    tags: list[str]
    # Null for templates, as the next three.
    media_type: str | None
    sha256: str | None
    bytes: int | None
    media: dict[str, Any] | None
    url: str | None
    # Templates: the files it needs, by slot name.
    slots: dict[str, Any] | None
    rights: StudioRights
    license: str
    attribution: str
    license_expires: date | None
    shared: bool
    retired: bool
    source_id: uuid.UUID | None
    recipe: dict[str, Any] | None
    origin: dict[str, Any]
    # This brand's projects that use the file; null in lists.
    used_in: list[str] | None
    created_at: datetime


class StudioLibraryPage(BaseModel):
    total: int
    items: list[StudioLibraryItemOut]


class StudioLookupOut(BaseModel):
    item: StudioLibraryItemOut | None


class StudioLibraryUseIn(In):
    item_id: uuid.UUID
    asset_id: AssetId | None = None


class StudioTemplateIn(In):
    project_id: str = Field(pattern=IDENT)
    revision: int = Field(ge=1)
    scene_id: str = Field(max_length=120)
    name: LibraryName
    tags: LibraryTags = []

    _text = field_validator("name")(_no_nul)


class StudioTemplateUseIn(In):
    item_id: uuid.UUID
    revision: int = Field(ge=1)
    # Slot name -> asset of this project. A slot left out takes its own library file, if used here.
    assets: dict[str, AssetId] = Field(default={}, max_length=100)
    # Position of the new scene; null = the end.
    index: int | None = Field(default=None, ge=0, le=500)


class StudioTemplateEditsOut(BaseModel):
    base_revision: int
    scene_id: str
    edits: list[Edit]
    # aspect: made for another picture shape, so check where things land.
    warnings: list[str]


# --- checks of a finished video ----------------------------------------------------------------


class StudioQaIn(In):
    asset_id: AssetId


class StudioQaCheck(BaseModel):
    # readable, format, shape, black, frozen, sound, loudness, length, captions, safe_area, logo,
    # rights. More may follow.
    id: str
    status: Literal["pass", "warn", "fail", "unknown"]
    detail: str
    # Where, in seconds of the video.
    at: list[tuple[float, float]] = []
    # Clips of the timeline, or assets, that it is about.
    clips: list[str] = []
    assets: list[str] = []


class StudioQaOut(BaseModel):
    revision: int
    # The finished video of this revision; null when it has to be exported first.
    asset_id: str | None
    measured_at: datetime | None
    # unknown: not measured yet. `pass` never means that a person need not look.
    status: Literal["pass", "warn", "fail", "unknown"]
    checks: list[StudioQaCheck]
    # Not checked by any program here.
    for_a_person: list[str]


# --- content that exists already -----------------------------------------------------------------


class StudioScanIn(In):
    idempotency_key: IdempotencyKey


class StudioContentFile(BaseModel):
    role: str
    # Below the production folder named in `source`.
    path: str
    bytes: int
    # Null: it changed or could not be read during the scan.
    sha256: str | None
    # False: it was there in an earlier scan.
    available: bool


class StudioContentPost(BaseModel):
    platform: Literal["instagram", "youtube", "threads"]
    post_id: str
    url: str | None
    published_at: datetime | None
    # unconfirmed: the production folder names a post, but not that it was seen online.
    status: Literal["published", "unconfirmed"]


class StudioContentReading(BaseModel):
    platform: Literal["instagram", "youtube", "threads"]
    observed_at: datetime
    # As in publication insights. A missing name is unknown, not 0.
    metrics: dict[str, Number]
    # Numbers of an earlier reading of the same hour or day, which this one did not have.
    older: dict[str, datetime] = {}


# Every field is always in the answer, also where a folder said nothing.
_ALL_SAID = ConfigDict(json_schema_serialization_defaults_required=True)


class StudioContentSchedule(BaseModel):
    platform: PlatformName
    # waiting: its publisher has not begun. sending: it has, the outcome is open.
    # uploaded: the platform has it, without a time. scheduled: the platform posts it at that
    # time by itself. confirming: sent, not seen yet.
    state: ExternalPostState
    at: datetime | None
    url: str | None
    published_at: datetime | None
    note: str | None


class StudioContentSeries(BaseModel):
    name: str
    part: int | None
    of: int | None


class StudioContentWork(BaseModel):
    """The last thing the production program said about a reel it is making."""

    step: str
    at: datetime | None
    error: str | None
    failures: int


class StudioContentQuality(BaseModel):
    score: Number | None
    passed: bool | None
    checks: dict[str, bool]
    scores: dict[str, Number]
    notes: str | None


class StudioContentYouTube(BaseModel):
    title: str
    description: str
    tags: list[str]


class StudioRetention(BaseModel):
    """How much of the video people watched, as the platform draws it."""

    platform: Literal["instagram", "youtube", "threads"]
    observed_at: datetime
    # [how far in the video from 0 to 1, how many watched there compared with all views]. Above 1:
    # that part was watched again.
    points: list[tuple[float, float]]


class StudioContentDetails(BaseModel):
    model_config = _ALL_SAID
    series: StudioContentSeries | None = None
    brief: str | None = None
    note: str | None = None
    # A reel that can stand in for a late one.
    backup: bool = False
    picture: bool = False
    work: StudioContentWork | None = None
    quality: StudioContentQuality | None = None
    youtube: StudioContentYouTube | None = None
    # Null: the platform gave no curve. It needs some views first.
    retention: StudioRetention | None = None


class StudioContentSummary(BaseModel):
    id: uuid.UUID
    # The production folder's name in the server's settings, and the path below it.
    source: str
    path: str
    title: str
    labels: StudioLabels
    seconds: float | None
    video_sha256: str | None
    video_available: bool
    cover_available: bool
    # The Studio project of this content, or another one with the same video; and the video in it.
    project_id: str | None
    project_asset_id: str | None
    # A newer video of this content waits in that project for a person's decision.
    project_waiting: bool = False
    # For .../content/{id}/file, while the file is there.
    video_path: str | None
    cover_path: str | None
    # How far the production outside Studio is. Null: it does not say.
    stage: ProductionStage | None
    scheduled_at: datetime | None
    schedule: list[StudioContentSchedule]
    series: StudioContentSeries | None
    posts: list[StudioContentPost]
    readings: int
    missing: bool
    first_seen_at: datetime
    last_seen_at: datetime


class StudioContentPage(BaseModel):
    # The names of the folders that a scan reads. Empty: none are set up for this brand.
    sources: list[str]
    total: int
    items: list[StudioContentSummary]


class StudioContentOut(BaseModel):
    item: StudioContentSummary
    caption: str
    files: list[StudioContentFile]
    # Files of the folder that were too many to note.
    files_left_out: int
    readings: list[StudioContentReading]
    details: StudioContentDetails


class StudioAccountDay(BaseModel):
    """An account as it was read on one day. Null: the platform did not say."""

    day: date
    observed_at: datetime
    # YouTube rounds these above 999 to three digits.
    followers: int | None
    posts: int | None
    # All views the account ever had.
    views: int | None
    # Of the whole day before: views, reach, profile_visits, interactions.
    of_day: dict[str, Number]


class StudioOutsideAccount(BaseModel):
    platform: Literal["instagram", "youtube", "threads"]
    account_id: str
    username: str | None
    # Oldest first; the last one is the newest reading.
    days: list[StudioAccountDay]


class StudioPostResult(BaseModel):
    content_id: uuid.UUID
    project_id: str | None
    title: str
    platform: Literal["instagram", "youtube", "threads"]
    url: str | None
    published_at: datetime
    # Null: no number was read yet.
    observed_at: datetime | None
    # Counted since the post went online. A missing name is unknown, not 0.
    metrics: dict[str, Number]
    # Of the numbers above, those that the newest reading did not have, with their own time.
    older: dict[str, datetime]
    # What it was about a day earlier (at least half a day); null when nothing that old is known.
    # A number is only here when it was read again since.
    earlier_at: datetime | None
    earlier: dict[str, Number]
    readings: int


class StudioReadError(BaseModel):
    platform: Literal["instagram", "youtube", "threads"]
    # The posts, the numbers only the owner sees (YouTube Analytics), or the account.
    part: Literal["posts", "private", "account"]
    text: str


class StudioResultsOut(BaseModel):
    """What the platforms say about posts and accounts that a program outside Studio is in charge
    of. Read there; Studio holds no login for them."""

    # When the platforms last answered, and when they will be asked next. Null: not known.
    taken_at: datetime | None
    next_at: datetime | None
    # A new reading was asked for and is not there yet.
    asked_at: datetime | None
    can_ask: bool
    errors: list[StudioReadError]
    accounts: list[StudioOutsideAccount]
    # Newest first.
    posts: list[StudioPostResult]


class StudioAskedOut(BaseModel):
    asked_at: datetime


class StudioFolderStatus(BaseModel):
    """What a campaign folder says about itself."""

    model_config = _ALL_SAID
    updated_at: datetime | None = None
    # Its publisher starts nothing new.
    paused: bool = False
    # The plan was replaced and the worker still reads the old one; restart it.
    plan_outdated: bool = False
    buffer_hours: Number | None = None
    buffer_target: Number | None = None
    first_gap: str | None = None
    timezone: str | None = None


class StudioRenderJob(BaseModel):
    id: str
    # The folder of the reel that it works on; null when it is not said.
    reel: str | None
    asked_at: datetime


class StudioRenderQueue(BaseModel):
    model_config = _ALL_SAID
    # silent: a job is open, but its program gave no sign of life for five minutes.
    state: Literal["idle", "waiting", "working", "paused", "silent"] = "idle"
    seen_at: datetime | None = None
    active: list[StudioRenderJob] = []
    pending: list[StudioRenderJob] = []
    # The last ten.
    failed: list[StudioRenderJob] = []
    # Null: unknown. Never estimated.
    pictures_left: int | None = None


class StudioContentSourceOut(BaseModel):
    name: str
    # When it was last read. An old time means that what is shown may be old too.
    seen_at: datetime
    available: bool
    status: StudioFolderStatus


class StudioProductionOut(BaseModel):
    """Production outside Studio, as its own programs wrote it down."""

    sources: list[StudioContentSourceOut]
    # Null: no render queue is set up for this brand.
    queue: StudioRenderQueue | None
    queue_seen_at: datetime | None
    # Seconds between two looks. 0: only a scan by hand.
    every_seconds: int
    stages: dict[ProductionStage, int]


# --- health --------------------------------------------------------------------------------------


class StudioDiskHealth(BaseModel):
    available: bool
    free_bytes: int | None
    minimum_free_bytes: int


class StudioWorkerHealth(BaseModel):
    # absent: it never ran here. stale: no sign of life for a while.
    state: Literal["idle", "busy", "paused", "stale", "stopped", "absent"]
    seen_at: datetime | None


class StudioQueueHealth(BaseModel):
    kind: str
    waiting: int
    running: int
    needs_review: int
    failed_last_day: int
    # Of the job that could have started longest ago.
    longest_wait_seconds: int | None


class StudioHealthOut(BaseModel):
    # False: `problems` says what a person has to look at.
    ok: bool
    problems: list[str]
    disk: StudioDiskHealth
    worker: StudioWorkerHealth
    creative_runner: StudioCreativeRunner
    queues: list[StudioQueueHealth]
    # What is switched on, by name.
    features: dict[str, bool]
    platforms_ready: dict[str, bool]
    content_folders: dict[str, list[str]]
