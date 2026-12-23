"""Workflow versions: v1 sequential definitions (Phase 2) and v2 graph definitions (Phase 3).

A workflow definition is a sequence of plugin steps, each pinned to an exact registered and
`active` plugin version. `create_version` writes an immutable `orch.workflow_versions` row
(version = previous + 1, sha256 of the canonical definition; an identical definition returns
the existing version). `start_run` turns a version into an ordinary `orch.tasks` row through
the existing `task_store.create_task`, so the existing orchestrator worker (`run_once`) runs it
with its leases, retries, cancellation and events. There is no second scheduler or queue.

Phase 3: a definition with `schema_version: 2` (app/workflows/definition.py) is compiled by
the pure compiler (app/workflows/compiler.py) against the pinned versions' registered
metadata; the version row stores the plan and its sha256. Its runs are `engine='graph'` tasks
of the same orch tables (app/orchestrator/graph_store.py), executed by the same worker.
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
from app.plugins import closure as closure_mod
from app.plugins import registry
from app.plugins.contract import Lifecycle, PermissionContext
from app.plugins.executor import REF_RE
from app.plugins.redact import canonical_json, digest
from app.runtime.policy import resolve_policy
from app.workflows import compiler as wf_compiler
from app.workflows.definition import WorkflowDefinitionV2
from app.workflows.definition import canonical_definition as canonical_v2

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


def parse_definition(raw: dict[str, Any]) -> WorkflowDefinition | WorkflowDefinitionV2:
    """v2 when `schema_version` is 2, else the Phase 2 v1 model (unchanged)."""
    if isinstance(raw, dict) and raw.get("schema_version") == 2:
        return WorkflowDefinitionV2.model_validate(raw)
    return WorkflowDefinition.model_validate(raw)


def compile_limits(settings: Settings) -> wf_compiler.CompileLimits:
    return wf_compiler.CompileLimits(
        max_steps=settings.ORCH_GRAPH_MAX_STEPS,
        max_parallel=settings.ORCH_GRAPH_MAX_PARALLEL,
        foreach_max_items=settings.ORCH_FOREACH_MAX_ITEMS,
    )


async def plugin_infos(db: AsyncSession, refs: list[str]) -> dict[str, wf_compiler.PluginInfo]:
    """Registered facts of the pinned versions (refs that do not parse or are not registered
    are left out; the compiler reports them)."""
    out: dict[str, wf_compiler.PluginInfo] = {}
    for ref in refs:
        try:
            plugin_id, version = registry.parse_ref(ref)
        except registry.RegistryError:
            continue
        row = await registry.get_version(db, plugin_id, version)
        if row is None:
            continue
        out[ref] = wf_compiler.PluginInfo(
            plugin_id=row.plugin_id,
            version=row.version,
            checksum=row.checksum,
            lifecycle=row.lifecycle,
            approval_required=row.approval_required,
            execution_mode=row.execution_mode,
            ai_usage=row.ai_usage,
            idempotent=row.idempotent,
            side_effect=row.side_effect,
            timeout_seconds=row.timeout_seconds,
            input_schema=dict(row.input_schema or {}),
            output_schema=dict(row.output_schema or {}),
            closure_checksum=getattr(row, "closure_checksum", None),
            artifact_sha256=getattr(row, "artifact_sha256", None),
        )
    return out


# Refusals resolve_policy reports at stage="compile" that depend on the dispatch, not on the
# pinned version: the run owner's scopes (checked again when a run is created, for that
# owner) and the sandbox launcher's isolation (only the executor can probe it). Everything
# else is final when the version is created.
COMPILE_DEFERRED = frozenset(
    {"permission_denied", "isolation_unavailable", "isolation_insufficient"}
)
START_DEFERRED = frozenset({"isolation_unavailable", "isolation_insufficient"})


async def verify_pins(
    db: AsyncSession, plan_plugins: dict[str, Any] | list[str]
) -> dict[str, closure_mod.PinnedChecksums]:
    """`closure.pinned_checksums` for every pinned ref, verified now. Refuses (409
    `integrity_mismatch`) a ref that does not verify (closure / artifact re-hash) or whose
    verified checksums differ from what the plan pinned (a plan given as a dict)."""
    refs = sorted(plan_plugins)
    pins = await closure_mod.pinned_checksums(db, refs)
    for ref in refs:
        pin = pins[ref]
        if not pin.verified:
            raise WorkflowError(409, "integrity_mismatch", f"{ref}: {pin.problem}")
        if isinstance(plan_plugins, dict):
            pinned = plan_plugins.get(ref) or {}
            for field_ in ("closure_checksum", "artifact_sha256"):
                want = pinned.get(field_)
                if want is not None and want != getattr(pin, field_):
                    raise WorkflowError(
                        409, "integrity_mismatch", f"{ref}: {field_} differs from the plan"
                    )
    return pins


async def compile_policy(
    db: AsyncSession,
    refs: list[str],
    *,
    settings: Settings,
    python_only: bool,
    permission: PermissionContext | None = None,
) -> None:
    """The unified policy at `stage="compile"` for every pinned version (workflow version
    creation when `permission` is None; run creation with the owner's permission
    otherwise). Integrity was verified just before (`verify_pins`); the stop target and the
    sandbox re-hash are dispatch checks (resolve_policy defers them at this stage)."""
    deferred = COMPILE_DEFERRED if permission is None else START_DEFERRED
    for ref in sorted(set(refs)):
        plugin_id, version = registry.parse_ref(ref)
        row = await registry.get_version(db, plugin_id, version)
        if row is None:
            raise WorkflowError(422, "unknown_plugin_version", f"{ref} is not registered")
        perm = permission or PermissionContext(
            user_id=None, scopes=frozenset(row.permissions or ())
        )
        decision = resolve_policy(
            row,
            perm,
            settings=settings,
            python_only=python_only,
            granted_secrets=await registry.granted_secrets(db, row),
            integrity_ok=True,
            stage="compile",
        )
        codes = [c for c in decision.refusals if c not in deferred]
        if codes == ["permission_denied"]:
            raise WorkflowError(403, "scope_not_allowed", f"{ref}: missing scope for plugin")
        if codes:
            raise WorkflowError(422, "plugin_not_eligible", f"{ref}: {', '.join(codes)}"[:300])


async def compile_v2(
    db: AsyncSession, defn: WorkflowDefinitionV2, *, settings: Settings
) -> wf_compiler.CompiledWorkflow:
    """Compile against the registry; config validation with the in-process specs."""
    infos = await plugin_infos(db, wf_compiler.plugin_refs(defn))
    try:
        compiled = wf_compiler.compile_workflow(defn, infos, compile_limits(settings))
    except wf_compiler.CompileError as exc:
        where = f"step {exc.step}: " if exc.step else ""
        raise WorkflowError(422, exc.code, f"{where}{exc.message}"[:300]) from exc
    for st in defn.steps:
        plugin_id, version = registry.parse_ref(st.plugin)
        spec = catalogue_mod.current().get(plugin_id, version)
        if spec is not None:
            try:
                spec.config_model.model_validate(st.config)
            except ValidationError as exc:
                raise WorkflowError(
                    422,
                    "invalid_definition",
                    f"step {st.key}: config has {exc.error_count()} problem(s)",
                ) from exc
    # Phase 3 integration: every exact pin verifies now (closure / artifact re-hash), and the
    # unified policy accepts it at stage="compile".
    pins = compiled.plan.get("plugins") or {}
    await verify_pins(db, list(pins))
    await compile_policy(db, list(pins), settings=settings, python_only=defn.python_only)
    return compiled


async def create_version(
    db: AsyncSession,
    defn: WorkflowDefinition | WorkflowDefinitionV2,
    *,
    actor: str,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[OrchWorkflowVersion, bool]:
    """(version row, created). Leaves committing to the caller."""
    now = now or datetime.now(UTC)
    compiled: wf_compiler.CompiledWorkflow | None = None
    if isinstance(defn, WorkflowDefinitionV2):
        compiled = await compile_v2(db, defn, settings=settings)
    else:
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
    sha = compiled.definition_sha256 if compiled is not None else definition_sha(defn)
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
        definition=(
            canonical_v2(defn)
            if isinstance(defn, WorkflowDefinitionV2)
            else canonical_definition(defn)
        ),
        sha256=sha,
        created_by=actor[:64],
        created_at=now,
        schema_version=2 if compiled is not None else 1,
        plan=compiled.plan if compiled is not None else None,
        plan_sha256=compiled.plan_sha256 if compiled is not None else None,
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
    inputs: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> RunStart:
    """Create the orch task for one run of an exact workflow version. Leaves committing to
    the caller.

    v1: `inputs` overrides literal inputs per step key (`{step_key: {name: value}}`).
    v2: `inputs` are the run inputs the definition declares (`{name: value}`); the run is an
    `engine='graph'` task with every static step pre-created."""
    row = await get_version(db, workflow_id, version)
    if row is None:
        raise WorkflowError(404, "not_found", "no such workflow version")
    if row.schema_version == 2:
        return await _start_graph_run(
            db,
            row,
            owner_user_id=owner_user_id,
            scopes=scopes,
            settings=settings,
            idempotency_key=idempotency_key,
            inputs=inputs,
            now=now,
        )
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


async def _start_graph_run(
    db: AsyncSession,
    row: OrchWorkflowVersion,
    *,
    owner_user_id: uuid.UUID,
    scopes: frozenset[str],
    settings: Settings,
    idempotency_key: str,
    inputs: dict[str, Any] | None,
    now: datetime | None,
) -> RunStart:
    """Version integrity and eligibility of every pinned version for this owner: the
    registered checksum must still be the one the plan pinned, the closure / artifact must
    re-verify now and equal the plan's pins (409 `integrity_mismatch`), and the unified
    policy must accept the version for this owner at stage="compile" (run creation)."""
    from app.orchestrator import graph_store

    plan = row.plan or {}
    if not plan or not row.plan_sha256:
        raise WorkflowError(409, "plan_missing", "this version has no compiled plan")
    plan_plugins: dict[str, Any] = dict(plan.get("plugins") or {})
    for ref, pinned in sorted(plan_plugins.items()):
        plugin_id, version = registry.parse_ref(ref)
        pv = await registry.get_version(db, plugin_id, version)
        if pv is None:
            raise WorkflowError(422, "unknown_plugin_version", f"{ref} is not registered")
        if pv.checksum != pinned.get("checksum"):
            raise WorkflowError(409, "integrity_mismatch", f"{ref} checksum differs from the plan")
    await verify_pins(db, plan_plugins)
    await compile_policy(
        db,
        list(plan_plugins),
        settings=settings,
        python_only=bool(plan.get("python_only")),
        permission=PermissionContext(user_id=owner_user_id, scopes=scopes),
    )
    task, created = await graph_store.create_graph_task(
        db,
        owner_user_id=owner_user_id,
        actor=f"user:{owner_user_id}",
        definition=row.definition,
        plan=plan,
        plan_sha256=row.plan_sha256,
        workflow_id=row.workflow_id,
        workflow_version=row.version,
        run_inputs=inputs,
        idempotency_key=idempotency_key,
        settings=settings,
        now=now,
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
    "WorkflowDefinitionV2",
    "WorkflowError",
    "WorkflowStep",
    "canonical_json",
    "compatible_workflow_versions",
    "compile_policy",
    "compile_v2",
    "create_version",
    "parse_definition",
    "start_run",
    "validate_definition",
    "verify_pins",
]
