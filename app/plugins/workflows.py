"""Minimal workflow versions (Phase 2; Phase 3 adds the DAG compiler on the same tables).

A workflow definition is a sequence of plugin steps, each pinned to an exact registered and
`active` plugin version. `create_version` writes an immutable `orch.workflow_versions` row
(version = previous + 1, sha256 of the canonical definition; an identical definition returns
the existing version). `start_run` turns a version into an ordinary `orch.tasks` row through
the existing `task_store.create_task`, so the existing orchestrator worker (`run_once`) runs it
with its leases, retries, cancellation and events. There is no second scheduler or queue.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.orch import OrchTask, OrchWorkflow, OrchWorkflowVersion
from app.orchestrator import task_store
from app.orchestrator.task_store import LEASE_MARGIN_SECONDS, StepIn, TaskError, TaskIn
from app.plugins import catalogue as catalogue_mod
from app.plugins import registry
from app.plugins.contract import Lifecycle
from app.plugins.executor import REF_RE
from app.plugins.redact import canonical_json, digest

WORKFLOW_ID_RE = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){0,4}$"
STEP_KEY_RE = r"^[a-z][a-z0-9_]{0,39}$"
WF_REF_RE = re.compile(
    r"^step:(?P<key>[a-z][a-z0-9_]{0,39})(?:\.(?P<path>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){0,7}))?$"
)


class WorkflowError(TaskError):
    pass


class WorkflowStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=STEP_KEY_RE)
    plugin: str = Field(min_length=3, max_length=140)  # "<plugin_id>@<x.y.z>", exact
    inputs: dict[str, Any] = Field(default_factory=dict)
    input_refs: dict[str, str] = Field(default_factory=dict, max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)
    # None = the plugin's declared limit (clamped to the orch lease cap at run creation).
    timeout_seconds: int | None = Field(default=None, ge=1, le=900)
    max_attempts: int = Field(default=1, ge=1, le=5)
    retry_backoff_seconds: int = Field(default=5, ge=0, le=3600)


class WorkflowDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=WORKFLOW_ID_RE, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    steps: list[WorkflowStep] = Field(min_length=1, max_length=50)

    @field_validator("steps")
    @classmethod
    def _unique_keys(cls, steps: list[WorkflowStep]) -> list[WorkflowStep]:
        keys = [s.key for s in steps]
        if len(set(keys)) != len(keys):
            raise ValueError("step keys must be unique")
        return steps


def canonical_definition(defn: WorkflowDefinition) -> dict[str, Any]:
    loaded: dict[str, Any] = defn.model_dump(mode="json")
    return loaded


def definition_sha(defn: WorkflowDefinition) -> str:
    return digest(canonical_definition(defn))


async def validate_definition(
    db: AsyncSession, defn: WorkflowDefinition, *, settings: Settings
) -> None:
    """Every plugin exactly pinned, registered and active; refs only to earlier steps;
    within the orch step and lease limits; configs valid for their plugins."""
    if len(defn.steps) > settings.ORCH_TASK_MAX_STEPS:
        raise WorkflowError(422, "too_many_steps", f"at most {settings.ORCH_TASK_MAX_STEPS} steps")
    max_timeout = settings.ORCH_TASK_LEASE_SECONDS - LEASE_MARGIN_SECONDS
    seen: set[str] = set()
    for st in defn.steps:
        where = f"step {st.key}"
        try:
            plugin_id, version = registry.parse_ref(st.plugin)
        except registry.RegistryError as exc:
            raise WorkflowError(422, exc.code, f"{where}: {exc.message}") from exc
        row = await registry.get_version(db, plugin_id, version)
        if row is None:
            raise WorkflowError(
                422, "unknown_plugin_version", f"{where}: {st.plugin} not registered"
            )
        if row.lifecycle != Lifecycle.active.value:
            raise WorkflowError(
                422, "plugin_not_active", f"{where}: {st.plugin} is {row.lifecycle}"
            )
        if row.approval_required:
            raise WorkflowError(422, "plugin_not_eligible", f"{where}: approval_required")
        if st.timeout_seconds is not None and st.timeout_seconds > max_timeout:
            raise WorkflowError(422, "timeout_exceeds_lease", f"{where}: timeout is too long")
        if set(st.inputs) & set(st.input_refs):
            raise WorkflowError(422, "invalid_definition", f"{where}: input and ref share a name")
        for name, ref in st.input_refs.items():
            if not task_store.REF_NAME_RE.match(name):
                raise WorkflowError(422, "invalid_definition", f"{where}: bad ref name")
            m = WF_REF_RE.match(ref)
            if m is None:
                raise WorkflowError(
                    422, "invalid_definition", f"{where}: refs are step:<earlier key>[.path]"
                )
            if m.group("key") not in seen:
                raise WorkflowError(
                    422, "invalid_definition", f"{where}: refs point only to earlier steps"
                )
        spec = catalogue_mod.current().get(plugin_id, version)
        if spec is not None:
            try:
                spec.config_model.model_validate(st.config)
            except ValidationError as exc:
                raise WorkflowError(
                    422, "invalid_definition", f"{where}: config has {exc.error_count()} problem(s)"
                ) from exc
        seen.add(st.key)


async def create_version(
    db: AsyncSession,
    defn: WorkflowDefinition,
    *,
    actor: str,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[OrchWorkflowVersion, bool]:
    """(version row, created). Leaves committing to the caller."""
    now = now or datetime.now(UTC)
    await validate_definition(db, defn, settings=settings)
    await db.execute(
        pg_insert(OrchWorkflow)
        .values(
            id=defn.id,
            title=defn.title,
            description=defn.description,
            created_by=actor[:64],
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    wf = await db.scalar(
        select(OrchWorkflow).where(OrchWorkflow.id == defn.id).with_for_update()
    )  # serialises version numbering per workflow
    assert wf is not None
    sha = definition_sha(defn)
    same = await db.scalar(
        select(OrchWorkflowVersion).where(
            OrchWorkflowVersion.workflow_id == defn.id, OrchWorkflowVersion.sha256 == sha
        )
    )
    if same is not None:
        return same, False
    last = await db.scalar(
        select(OrchWorkflowVersion.version)
        .where(OrchWorkflowVersion.workflow_id == defn.id)
        .order_by(OrchWorkflowVersion.version.desc())
        .limit(1)
    )
    wf.title = defn.title
    wf.description = defn.description
    row = OrchWorkflowVersion(
        workflow_id=defn.id,
        version=(last or 0) + 1,
        definition=canonical_definition(defn),
        sha256=sha,
        created_by=actor[:64],
        created_at=now,
    )
    db.add(row)
    await db.flush()
    return row, True


async def get_version(
    db: AsyncSession, workflow_id: str, version: int
) -> OrchWorkflowVersion | None:
    row: OrchWorkflowVersion | None = await db.scalar(
        select(OrchWorkflowVersion).where(
            OrchWorkflowVersion.workflow_id == workflow_id, OrchWorkflowVersion.version == version
        )
    )
    return row


@dataclass(frozen=True, slots=True)
class RunStart:
    task: OrchTask
    created: bool


async def start_run(
    db: AsyncSession,
    workflow_id: str,
    version: int,
    *,
    owner_user_id: uuid.UUID,
    scopes: frozenset[str],
    settings: Settings,
    idempotency_key: str,
    inputs: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> RunStart:
    """Create the orch task for one run of an exact workflow version. `inputs` overrides
    literal inputs per step key. Leaves committing to the caller."""
    row = await get_version(db, workflow_id, version)
    if row is None:
        raise WorkflowError(404, "not_found", "no such workflow version")
    defn = WorkflowDefinition.model_validate(row.definition)
    overrides = inputs or {}
    unknown = set(overrides) - {s.key for s in defn.steps}
    if unknown:
        raise WorkflowError(422, "unknown_step_key", ", ".join(sorted(unknown))[:200])
    ordinal = {s.key: i for i, s in enumerate(defn.steps, start=1)}
    steps: list[StepIn] = []
    for st in defn.steps:
        refs: dict[str, str] = {}
        for name, ref in st.input_refs.items():
            m = WF_REF_RE.match(ref)
            assert m is not None  # validated when the version was created
            path = m.group("path")
            refs[name] = f"step:{ordinal[m.group('key')]}" + (f".{path}" if path else "")
        step_inputs = {**st.inputs, **overrides.get(st.key, {})}
        if set(step_inputs) & set(refs):
            raise WorkflowError(422, "invalid_inputs", f"step {st.key}: input overrides a ref")
        steps.append(
            StepIn(
                name=st.key,
                agent_id=task_store.PLUGIN_AGENT_ID,
                action=f"{task_store.PLUGIN_ACTION_PREFIX}{st.plugin}",
                input={"inputs": step_inputs, "input_refs": refs, "config": st.config},
                max_attempts=st.max_attempts,
                retry_backoff_seconds=st.retry_backoff_seconds,
                **({"timeout_seconds": st.timeout_seconds} if st.timeout_seconds else {}),
            )
        )
    task, created = await task_store.create_task(
        db,
        owner_user_id=owner_user_id,
        actor=f"user:{owner_user_id}",
        body=TaskIn(title=defn.title, steps=steps),
        idempotency_key=idempotency_key,
        scopes=scopes,
        settings=settings,
        now=now,
        workflow_id=workflow_id,
        workflow_version=version,
    )
    return RunStart(task=task, created=created)


async def compatible_workflow_versions(
    db: AsyncSession, plugin_id: str, version: str
) -> list[tuple[str, int]]:
    """Workflow versions whose definition pins exactly this plugin version."""
    rows = (
        await db.execute(
            select(OrchWorkflowVersion.workflow_id, OrchWorkflowVersion.version)
            .where(
                OrchWorkflowVersion.definition["steps"].contains(
                    [{"plugin": f"{plugin_id}@{version}"}]
                )
            )
            .order_by(OrchWorkflowVersion.workflow_id, OrchWorkflowVersion.version)
        )
    ).all()
    return [(w, int(v)) for w, v in rows]


__all__ = [
    "REF_RE",
    "WorkflowDefinition",
    "WorkflowError",
    "WorkflowStep",
    "canonical_json",
    "compatible_workflow_versions",
    "create_version",
    "start_run",
    "validate_definition",
]
