"""Motion graphics made of HTML (docs/60-studio-motion.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

from app.schemas.studio import In, StudioJobOut

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class StudioMotionIn(In):
    name: Name
    html: str = Field(
        min_length=20, max_length=200_000,
        description="One page in the HyperFrames composition format with all it needs inside",
    )  # fmt: skip
    values: dict[Annotated[str, StringConstraints(max_length=80)], Any] = Field(
        default={}, max_length=60, description="For what data-composition-variables declares"
    )
    # Left out: the page's data-duration, else 5.
    seconds: float | None = Field(default=None, ge=0.2, le=60)
    # Left out: the page's data-width and data-height, else the project's size.
    width: int | None = Field(default=None, ge=240, le=3840)
    height: int | None = Field(default=None, ge=240, le=3840)


class StudioMotionItem(BaseModel):
    asset_id: str
    name: str
    seconds: float
    width: int
    height: int
    available: bool
    created_at: datetime


class StudioMotionsOut(BaseModel):
    # False: this server draws no graphics now. What was drawn before stays usable.
    enabled: bool
    items: list[StudioMotionItem]


class StudioMotionOut(StudioMotionItem):
    html: str
    values: dict[str, Any]


__all__ = ["StudioJobOut", "StudioMotionIn", "StudioMotionItem", "StudioMotionOut"]
