"""Request and response bodies of /api/v1/studio (docs/54-studio.md)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.studio.documents import FOLDER, IDENT, MAX_CAPTION

Capability = Literal["view", "edit", "approve", "publish", "connect"]
AssetId = Annotated[str, StringConstraints(pattern=IDENT)]
PostType = Literal["reel", "image", "carousel", "story", "video", "short", "text"]
JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "needs_review"]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{8,120}$")]


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _no_nul(v: str | None) -> str | None:
    if v is not None and "\x00" in v:
        raise ValueError("text must not contain NUL characters")
    return v


class BrandOut(Out):
    id: str
    name: str
    capabilities: list[Capability]


class GrantIn(In):
    capabilities: list[Capability] = Field(min_length=1, max_length=5)


class GrantOut(Out):
    brand_id: str
    user_id: uuid.UUID
    email: str
    capabilities: list[Capability]
    granted_by: uuid.UUID | None
    created_at: datetime


class StudioImportIn(In):
    folder: str = Field(pattern=FOLDER)
    idempotency_key: IdempotencyKey


class JobOut(Out):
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


class AssetOut(Out):
    id: str
    role: str
    origin: str
    media_type: str
    sha256: str
    bytes: int
    license: str
    attribution: str
    available: bool
    # Same-origin URL with byte ranges; null once retention removed the file.
    url: str | None


class RevisionSummary(Out):
    number: int
    title: str
    render_required: bool
    content_hash: str
    note: str
    created_by: uuid.UUID | None
    created_at: datetime


class RevisionOut(RevisionSummary):
    caption: str
    video_asset_id: str | None
    cover_asset_id: str | None
    visual_hash: str
    timeline_validation: str
    frame_edit: dict[str, Any] | None
    timeline: dict[str, Any] | None


class ProjectSummary(Out):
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


class ProjectPage(BaseModel):
    items: list[ProjectSummary]
    next_cursor: str | None


class ApprovalOut(Out):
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


class ProjectOut(ProjectSummary):
    caption: str
    content_hash: str
    assets: list[AssetOut]
    approval: ApprovalOut | None


class RevisionIn(In):
    base_revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    caption: str | None = Field(default=None, max_length=MAX_CAPTION)
    # Send null to remove the cover; leave it out to keep it.
    cover_asset_id: AssetId | None = None
    timeline: dict[str, Any] | None = None
    note: str = Field(default="", max_length=300)

    _text = field_validator("title", "caption", "note")(_no_nul)


class DestinationIn(In):
    account_id: uuid.UUID
    post_type: PostType
    # Left out = the revision's own title and caption. Whatever applies is what gets approved.
    title: str | None = Field(default=None, max_length=200)
    caption: str | None = Field(default=None, max_length=MAX_CAPTION)
    media_asset_ids: list[AssetId] = Field(default_factory=list, max_length=20)
    options: dict[str, str | bool | int] = Field(default_factory=dict, max_length=20)

    _text = field_validator("title", "caption")(_no_nul)


class ApprovalIn(In):
    revision: int = Field(ge=1)
    # The export of this revision; left out when the original video is unchanged.
    video_asset_id: AssetId | None = None
    destinations: list[DestinationIn] = Field(min_length=1, max_length=20)


class AccountOut(Out):
    id: uuid.UUID
    platform: Literal["instagram", "youtube", "threads"]
    external_id: str
    username: str
    status: Literal["connected", "needs_reconnect", "disconnected"]
    scopes: list[str]
    token_expires_at: datetime | None
    last_error_code: str | None
    connected_at: datetime


class PublishingStatus(BaseModel):
    enabled: bool
    platforms: dict[Literal["instagram", "threads", "youtube"], bool]
    # A post is sent within this time after its slot, or not at all.
    max_late_minutes: int


class ConnectIn(In):
    platform: Literal["instagram", "threads", "youtube"]


class ConnectOut(BaseModel):
    authorize_url: str
    expires_in: int


class CompleteOut(BaseModel):
    account: AccountOut
    reconnected: bool


class DisconnectOut(BaseModel):
    account: AccountOut
    # Waiting posts that were cancelled with it.
    cancelled: list[uuid.UUID]


class SlotIn(In):
    account_id: uuid.UUID
    publish_at: datetime


class ScheduleIn(In):
    approval_id: uuid.UUID
    slots: list[SlotIn] = Field(min_length=1, max_length=20)
    idempotency_key: IdempotencyKey


class RescheduleIn(In):
    publish_at: datetime


class ResolveIn(In):
    outcome: Literal["published", "not_posted"]
    # The post you found; needed for "published" only.
    post_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")

    @model_validator(mode="after")
    def _post_id(self) -> ResolveIn:
        if (self.outcome == "published") != (self.post_id is not None):
            raise ValueError("post_id is needed for 'published' and only for it")
        return self


PublicationStatus = Literal[
    "scheduled", "processing", "publishing", "published", "failed", "missed", "needs_review",
    "cancelled",
]  # fmt: skip


class PublicationOut(Out):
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


class PublicationEventOut(Out):
    event: str
    # Null = the worker.
    actor: uuid.UUID | None
    details: dict[str, Any]
    created_at: datetime


class PublicationWithEvents(PublicationOut):
    events: list[PublicationEventOut]
