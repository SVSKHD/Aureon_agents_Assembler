"""The closed catalogue of actions a task step may run (docs/45 sections 5-7).

A step names an action from this table. Nothing else can run: a client cannot send a URL,
a command or an unlisted action. Each entry fixes:

* the agent it belongs to (must match the registry, docs/42),
* whether it is idempotent (a retry after an unknown outcome is safe only then),
* whether it needs an approval before it runs,
* the scopes the owner's token must carry,
* the input model that validates the step's input.

Live trading is not in this catalogue, and the approval engine refuses trading kinds anyway
(docs/29).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoInput(_Strict):
    pass


class FreefallSubmitInput(_Strict):
    session_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(min_length=1, max_length=4000)
    background: bool = False


class FreefallCancelInput(_Strict):
    task_id: str = Field(min_length=1, max_length=128)


@dataclass(frozen=True, slots=True)
class ActionSpec:
    name: str
    agent_id: str
    input_model: type[BaseModel]
    # Retrying after an unknown outcome is safe. Freefall task submit is keyed by the
    # Idempotency-Key header, so a repeat with the same key cannot create a second task.
    idempotent: bool
    approval_required: bool
    scopes: frozenset[str]
    description: str


ACTIONS: Final[dict[str, ActionSpec]] = {
    "freefall.capabilities": ActionSpec(
        name="freefall.capabilities",
        agent_id="freefall",
        input_model=NoInput,
        idempotent=True,
        approval_required=False,
        scopes=frozenset({"freefall:read"}),
        description="Read Freefall's advertised capabilities. Read-only.",
    ),
    "freefall.task.submit": ActionSpec(
        name="freefall.task.submit",
        agent_id="freefall",
        input_model=FreefallSubmitInput,
        idempotent=True,
        approval_required=True,
        scopes=frozenset({"freefall:tasks:manage"}),
        description="Submit an instruction to a Freefall session. Needs approval first.",
    ),
    "freefall.task.cancel": ActionSpec(
        name="freefall.task.cancel",
        agent_id="freefall",
        input_model=FreefallCancelInput,
        idempotent=True,
        approval_required=False,
        scopes=frozenset({"freefall:tasks:manage"}),
        description="Cancel a Freefall task. Stopping is always allowed without approval.",
    ),
}


def get_action(name: str) -> ActionSpec | None:
    return ACTIONS.get(name)


def validate_input(spec: ActionSpec, raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise a step's input. Raises pydantic.ValidationError on bad input."""
    return spec.input_model.model_validate(raw).model_dump()
