"""Workflow definition v2 (`schema_version: 2`, PHASE_3_CONTRACTS.md section 6).

Structure only: these models check shapes and local bounds. Everything that needs the whole
graph or the pinned plugin versions (cycles, ancestor refs, schema compatibility, foreach
bounds against settings, python_only) is the compiler's job (app/workflows/compiler.py), so
it can report a precise problem code instead of a generic validation error.

Step inputs (`inputs`) map an input name to one of:

* a literal JSON value;
* ``{"$input": "<run input name>"}``: a run input, bound when the run is created;
* ``{"$ref": "step:<key>[.path]"}``: an ancestor step's output (same as `input_refs`);
* ``{"$first": ["step:<a>[.path]", "step:<b>[.path]", ...]}``: the first of these ancestor
  refs whose step succeeded (lets a step consume an optional branch's output);
* ``{"$item": "[path]"}``: inside a `foreach` step, the current element (or a path in it).

The v1 (Phase 2) sequential definition stays in app/plugins/workflows.py and is unchanged.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

STEP_KEY_RE = r"^[a-z][a-z0-9_]{0,63}$"
WORKFLOW_ID_RE = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){0,4}$"
INPUT_NAME_RE = r"^[a-z][a-z0-9_]{0,63}$"
PATH_RE = r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){0,7}"
# step:<key>[.path] (v2 refs are by key; v1 keeps step:<ordinal>).
GRAPH_REF_RE = re.compile(rf"^step:(?P<key>[a-z][a-z0-9_]{{0,63}})(?:\.(?P<path>{PATH_RE}))?$")
ITEM_PATH_RE = re.compile(rf"^(?:{PATH_RE})?$")
REF_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
INPUT_NAME_PATTERN = re.compile(INPUT_NAME_RE)

TriggerRule = Literal["all_success", "none_failed", "all_done"]
OnFailure = Literal["fail_run", "continue"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Budget(_Strict):
    max_steps: int | None = Field(default=None, ge=1, le=1024)
    max_cpu_seconds: int | None = Field(default=None, ge=1, le=86_400)
    max_wall_seconds: int | None = Field(default=None, ge=1, le=7 * 86_400)
    max_ai_calls: int | None = Field(default=None, ge=0, le=10_000)


class RetryPolicy(_Strict):
    max_attempts: int = Field(default=1, ge=1, le=10)
    backoff_seconds: int = Field(default=5, ge=0, le=3600)
    max_backoff_seconds: int | None = Field(default=None, ge=0, le=86_400)


class Foreach(_Strict):
    items: str = Field(min_length=6, max_length=200)  # step:<key>[.path] -> an array
    # Optional here so the compiler can name the problem (`unbounded_foreach`).
    max_items: int | None = Field(default=None, ge=1)


class InputSpec(BaseModel):
    """A run input: a JSON Schema fragment. Only `type`, `default` and `description` are
    interpreted; the run's value must have the declared JSON type."""

    model_config = ConfigDict(extra="allow")

    type: Literal["string", "number", "integer", "boolean", "object", "array"]
    default: Any = None
    description: str = Field(default="", max_length=500)


class StepV2(_Strict):
    key: str = Field(pattern=STEP_KEY_RE)
    name: str | None = Field(default=None, min_length=1, max_length=100)
    plugin: str = Field(min_length=3, max_length=140)  # "<plugin_id>@<x.y.z>", exact
    depends_on: list[str] = Field(default_factory=list, max_length=32)
    inputs: dict[str, Any] = Field(default_factory=dict, max_length=32)
    input_refs: dict[str, str] = Field(default_factory=dict, max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)
    when: Any = None  # condition AST (app/workflows/conditions.py)
    trigger_rule: TriggerRule = "all_success"
    foreach: Foreach | None = None
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    # None = the plugin's declared limit. <= 900: step leases are renewed by heartbeat.
    timeout_seconds: int | None = Field(default=None, ge=1, le=900)
    on_failure: OnFailure = "fail_run"


class WorkflowDefinitionV2(_Strict):
    schema_version: Literal[2]
    id: str = Field(pattern=WORKFLOW_ID_RE, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    python_only: bool = True
    max_parallel: int | None = Field(default=None, ge=1, le=16)
    budget: Budget = Field(default_factory=Budget)
    inputs: dict[str, InputSpec] = Field(default_factory=dict, max_length=64)
    steps: list[StepV2] = Field(min_length=1, max_length=256)


def canonical_definition(defn: WorkflowDefinitionV2) -> dict[str, Any]:
    loaded: dict[str, Any] = defn.model_dump(mode="json")
    return loaded


def is_v2(raw: dict[str, Any]) -> bool:
    return isinstance(raw, dict) and raw.get("schema_version") == 2


__all__ = [
    "GRAPH_REF_RE",
    "INPUT_NAME_PATTERN",
    "ITEM_PATH_RE",
    "REF_NAME_RE",
    "Budget",
    "Foreach",
    "InputSpec",
    "RetryPolicy",
    "StepV2",
    "WorkflowDefinitionV2",
    "canonical_definition",
    "is_v2",
]
