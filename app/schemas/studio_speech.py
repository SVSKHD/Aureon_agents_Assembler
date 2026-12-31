"""When each word of a recording is said (docs/61-studio-speech.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.schemas.studio import In, StudioJobOut

Language = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Second = Annotated[float, Field(ge=0, le=3600, allow_inf_nan=False)]
Sure = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
# [text, begins, ends, how sure]: a list each, for a talk has thousands of them.
Word = tuple[Text, Second, Second, Sure]


class StudioHearIn(In):
    language: Language | None = Field(default=None, description="Left out: it is recognised")
    script: str | None = Field(
        default=None, max_length=100_000, description="What is said, if it is known"
    )
    again: bool = Field(default=False, description="Replace words that are there already")


class StudioWordsIn(In):
    language: Language
    words: list[Word] = Field(max_length=20_000)

    @model_validator(mode="after")
    def _forwards(self) -> StudioWordsIn:
        if any(b <= a for _, a, b, _ in self.words):
            raise ValueError("every word ends after it begins")
        return self


class StudioWordsOut(BaseModel):
    # Languages this server can hear; "any": it recognises the language itself. Empty: none.
    hears: list[str]
    # null: nobody listened yet
    words: list[Word] | None
    language: str | None
    source: Literal["heard", "given"] | None
    # The spelling follows a script.
    script: bool
    made_at: datetime | None


__all__ = ["StudioHearIn", "StudioJobOut", "StudioWordsIn", "StudioWordsOut"]
