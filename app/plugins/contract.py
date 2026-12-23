"""The universal plugin contract (Phase 2, docs/platform/PLUGIN_CONTRACT.md).

A plugin is one versioned, typed Python capability. It generalises the orchestrator's
`ActionSpec` (app/orchestrator/actions.py): same rules (closed catalogue, pydantic models with
`extra="forbid"`, declared idempotency, approval and scopes), plus identity, execution limits,
security declarations, lifecycle and provenance.

Rules enforced here (tests: tests/test_plugins_contract_unit.py):

* `(plugin_id, version)` is immutable once published: the registry refuses the same pair with a
  different checksum (app/plugins/registry.py).
* `side_effect != "none"` forces `approval_required=True` and `retry_eligible` only when the
  plugin is idempotent.
* Built-in handlers are referenced by import path of code in this repository only; the registry
  never imports a module named by a user or a database row (no dynamic plugin loading in Phase 2).
* `creation_method="ai_generated"` and `"imported"` plugins can be *described* but never executed
  in-process: `execution_mode` must be `"sandbox"` for them, and Phase 2 has no sandbox runtime.
"""

from __future__ import annotations

import contextvars
import enum
import hashlib
import inspect
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,4}$")
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){0,3}$")
SECRET_REF_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


class Category(enum.StrEnum):
    ingestion = "ingestion"
    transformation = "transformation"
    analysis = "analysis"
    text = "text"
    reporting = "reporting"
    research = "research"
    integration = "integration"  # wraps an external/agent action (orch ACTIONS)
    control = "control"


class Determinism(enum.StrEnum):
    deterministic = "deterministic"  # same input + config -> same output, no clock/network/AI
    nondeterministic = "nondeterministic"


class SideEffect(enum.StrEnum):
    none = "none"  # pure: reads only its input
    artifact = "artifact"  # writes an artifact owned by the run's user (low risk)
    internal_write = "internal_write"  # writes Aureon state
    external_write = "external_write"  # acts outside Aureon (always approval)
    # Phase 3: stops/cancels work elsewhere (e.g. orch.freefall.task.cancel). Not read-only:
    # it needs an authorized, task-scoped target (app/runtime/policy.py) and is never
    # retried blindly. Idempotent by nature (stopping twice = stopped).
    stop = "stop"


class NetworkAccess(enum.StrEnum):
    none = "none"
    allowlist = "allowlist"  # Phase 3+: only through the egress proxy


class FilesystemAccess(enum.StrEnum):
    none = "none"
    scratch = "scratch"  # a per-execution temporary directory (Phase 3 sandbox)
    read_data_root = "read_data_root"


class Trust(enum.StrEnum):
    builtin = "builtin"  # code in this repository, reviewed through normal PRs
    reviewed = "reviewed"  # imported/generated, approved by a human after validation
    untrusted = "untrusted"


class Lifecycle(enum.StrEnum):
    draft = "draft"
    validated = "validated"
    pending_approval = "pending_approval"  # Phase 3: an ApprovalGate request is open
    approved = "approved"
    active = "active"
    disabled = "disabled"
    deprecated = "deprecated"
    revoked = "revoked"


class CreationMethod(enum.StrEnum):
    builtin = "builtin"
    imported = "imported"
    ai_generated = "ai_generated"


class ExecutionMode(enum.StrEnum):
    inproc = "inproc"  # trusted built-in, in the orchestrator worker (Phase 2)
    worker = "worker"  # an existing domain worker (research, imaging, Freefall...)
    sandbox = "sandbox"  # isolated container (Phase 3); never available in Phase 2


# Legal lifecycle moves. `revoked` is terminal. Executions are eligible only in `active` and
# (with a warning event) `deprecated`.
LIFECYCLE_MOVES: dict[Lifecycle, frozenset[Lifecycle]] = {
    Lifecycle.draft: frozenset({Lifecycle.validated, Lifecycle.revoked}),
    # Phase 3: approval always goes through an ApprovalGate request (pending_approval).
    Lifecycle.validated: frozenset(
        {Lifecycle.pending_approval, Lifecycle.draft, Lifecycle.revoked}
    ),
    Lifecycle.pending_approval: frozenset(
        {Lifecycle.approved, Lifecycle.validated, Lifecycle.revoked}
    ),
    Lifecycle.approved: frozenset({Lifecycle.active, Lifecycle.revoked}),
    Lifecycle.active: frozenset({Lifecycle.disabled, Lifecycle.deprecated, Lifecycle.revoked}),
    Lifecycle.disabled: frozenset({Lifecycle.active, Lifecycle.deprecated, Lifecycle.revoked}),
    Lifecycle.deprecated: frozenset({Lifecycle.active, Lifecycle.disabled, Lifecycle.revoked}),
    Lifecycle.revoked: frozenset(),
}
EXECUTABLE_STATES: frozenset[Lifecycle] = frozenset({Lifecycle.active, Lifecycle.deprecated})


def can_move(src: Lifecycle, dst: Lifecycle) -> bool:
    return dst in LIFECYCLE_MOVES[src]


class Strict(BaseModel):
    """Base for plugin input/output/config models (same rule as ActionSpec inputs)."""

    model_config = ConfigDict(extra="forbid")


class NoConfig(Strict):
    pass


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    timeout_seconds: int = 30
    max_input_bytes: int = 5_000_000
    max_output_bytes: int = 2_000_000
    memory_mb: int = 256  # enforced in the Phase 3 sandbox; advisory in-process
    cpu_seconds: int = 30  # idem


@dataclass(frozen=True, slots=True)
class Security:
    permissions: frozenset[str] = frozenset()  # orchestrator scopes the caller must hold
    network: NetworkAccess = NetworkAccess.none
    filesystem: FilesystemAccess = FilesystemAccess.none
    secret_refs: frozenset[str] = frozenset()  # setting NAMES only, never values
    approval_required: bool = False
    trust: Trust = Trust.builtin


@dataclass(frozen=True, slots=True)
class Provenance:
    creation_method: CreationMethod = CreationMethod.builtin
    author: str = "aureon"
    source_ref: str = ""  # "module:function" for built-ins
    dependencies: tuple[tuple[str, str], ...] = ()  # (distribution, version spec)
    test_refs: tuple[str, ...] = ()  # pytest node ids that cover this version
    wraps: str | None = (
        None  # the existing implementation wrapped, e.g. "app.agents.research.indicators.ema"
    )


Handler = Callable[["PluginContext", Any, Any], Any]


@dataclass(frozen=True, slots=True)
class PluginSpec:
    # identity
    plugin_id: str
    name: str
    description: str
    version: str
    category: Category
    capabilities: frozenset[str]
    # execution
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Handler | None
    config_model: type[BaseModel] = NoConfig
    determinism: Determinism = Determinism.deterministic
    idempotent: bool = True
    retry_eligible: bool = True
    side_effect: SideEffect = SideEffect.none
    execution_mode: ExecutionMode = ExecutionMode.inproc
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    # security
    security: Security = field(default_factory=Security)
    # provenance
    provenance: Provenance = field(default_factory=Provenance)
    # AI dependency (docs/platform/06): built-ins are "none"
    ai_usage: Literal["none", "optional", "required"] = "none"
    replaces_ai_purpose: str | None = None  # an AI purpose this deterministic plugin can replace
    tags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        problems = contract_problems(self)
        if problems:
            raise ValueError(f"invalid plugin {self.plugin_id}@{self.version}: {problems}")

    @property
    def ref(self) -> str:
        return f"{self.plugin_id}@{self.version}"

    def schemas(self) -> dict[str, Any]:
        return {
            "input": self.input_model.model_json_schema(),
            "output": self.output_model.model_json_schema(),
            "config": self.config_model.model_json_schema(),
        }


def contract_problems(spec: PluginSpec) -> list[str]:
    p: list[str] = []
    if not PLUGIN_ID_RE.match(spec.plugin_id):
        p.append("plugin_id must be dotted lower-case (2-5 parts)")
    if not SEMVER_RE.match(spec.version):
        p.append("version must be semver MAJOR.MINOR.PATCH")
    if not 1 <= len(spec.name) <= 120 or not 1 <= len(spec.description) <= 2000:
        p.append("name/description length")
    if not spec.capabilities:
        p.append("at least one capability tag")
    p += [f"bad capability {c!r}" for c in spec.capabilities if not CAPABILITY_RE.match(c)]
    p += [f"bad secret ref {s!r}" for s in spec.security.secret_refs if not SECRET_REF_RE.match(s)]
    for m in (spec.input_model, spec.output_model, spec.config_model):
        if m.model_config.get("extra") != "forbid":
            p.append(f"{m.__name__} must forbid extra fields")
    if spec.side_effect in (SideEffect.internal_write, SideEffect.external_write):
        if not spec.security.approval_required:
            p.append("write side effects require approval")
    if spec.retry_eligible and not spec.idempotent:
        p.append("only idempotent plugins may be retry-eligible")
    if spec.determinism is Determinism.deterministic and spec.ai_usage != "none":
        p.append("a deterministic plugin cannot use AI")
    if spec.provenance.creation_method is not CreationMethod.builtin:
        if spec.execution_mode is not ExecutionMode.sandbox:
            p.append("imported/AI-generated plugins can only run in the sandbox")
        if spec.handler is not None:
            p.append("imported/AI-generated plugins carry no in-process handler")
    elif spec.execution_mode is ExecutionMode.inproc and spec.handler is None:
        p.append("in-process plugins need a handler")
    if not 1 <= spec.limits.timeout_seconds <= 900:
        p.append("timeout_seconds 1..900")
    return p


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def source_checksum(spec: PluginSpec) -> str:
    """sha256 over everything that defines behaviour: the handler's source (built-ins), the
    schemas and every declared field. A change to any of them is a new version."""
    h = hashlib.sha256()
    if spec.handler is not None:
        try:
            src = inspect.getsource(spec.handler)
        except (OSError, TypeError):
            src = getattr(spec.handler, "__qualname__", repr(spec.handler))
        h.update(src.encode())
    h.update(_canonical(spec.schemas()).encode())
    h.update(
        _canonical(
            {
                "id": spec.plugin_id,
                "version": spec.version,
                "category": spec.category,
                "capabilities": sorted(spec.capabilities),
                "determinism": spec.determinism,
                "idempotent": spec.idempotent,
                "retry": spec.retry_eligible,
                "side_effect": spec.side_effect,
                "mode": spec.execution_mode,
                "limits": spec.limits,
                "security": {
                    "permissions": sorted(spec.security.permissions),
                    "network": spec.security.network,
                    "filesystem": spec.security.filesystem,
                    "secrets": sorted(spec.security.secret_refs),
                    "approval": spec.security.approval_required,
                    "trust": spec.security.trust,
                },
                "deps": spec.provenance.dependencies,
                "ai_usage": spec.ai_usage,
            }
        ).encode()
    )
    return h.hexdigest()


# --- execution contract (docs/platform/EXECUTION_CONTRACT.md) --------------------------------


class ErrorClass(enum.StrEnum):
    """Error classification. The orch retry rules (app/orchestrator/tasks.py) key on the codes
    `timeout`, `upstream_error`, `unreachable`, `not_configured`; plugin codes map onto them."""

    invalid_input = "invalid_input"  # final
    invalid_config = "invalid_config"  # final
    invalid_output = "invalid_output"  # final: the plugin broke its own contract
    input_too_large = "input_too_large"  # final
    output_too_large = "output_too_large"  # final
    not_eligible = "not_eligible"  # final: lifecycle/permission/mode
    permission_denied = "permission_denied"  # final
    timeout = "timeout"  # retryable when idempotent
    plugin_error = "plugin_error"  # final: the handler raised a PluginError
    internal_error = "internal_error"  # retryable when idempotent (unexpected exception)
    unresolved_reference = "unresolved_reference"  # final: a $ref did not resolve
    # Phase 3
    cancelled = "cancelled"  # final: the run or step was cancelled while executing
    policy_violation = "policy_violation"  # final: the workload broke its execution policy
    resource_exhausted = "resource_exhausted"  # final: memory/CPU/pids/output hard limit hit
    isolation_unavailable = "isolation_unavailable"  # final: required isolation not present
    integrity_error = "integrity_error"  # final: checksum/artifact verification failed


RETRYABLE: frozenset[ErrorClass] = frozenset({ErrorClass.timeout, ErrorClass.internal_error})


class PluginError(Exception):
    """Raised by a handler for a *domain* failure with a safe, short code and message
    (never data values, never secrets)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.code = code[:64]
        self.message = message[:300]


class PermissionContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    user_id: uuid.UUID | None = None
    role: str = "user"
    scopes: frozenset[str] = frozenset()


class ExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    correlation_id: uuid.UUID
    workflow_id: str | None = None
    workflow_version: int | None = None
    run_id: uuid.UUID | None = None  # orch.tasks.id
    step_id: uuid.UUID | None = None  # orch.task_steps.id
    plugin_id: str
    plugin_version: str  # exact: never a range, never "latest"
    inputs: dict[str, Any] = Field(default_factory=dict)  # resolved values
    input_refs: dict[str, str] = Field(default_factory=dict)  # name -> "exec:<uuid>[.path]"
    config: dict[str, Any] = Field(default_factory=dict)
    permission: PermissionContext = Field(default_factory=PermissionContext)
    idempotency_key: str = Field(min_length=1, max_length=200)
    timeout_seconds: int | None = Field(default=None, ge=1, le=900)
    attempt: int = Field(default=1, ge=1, le=10)
    parent_event_id: uuid.UUID | None = None
    # Phase 3 (set by the graph engine; None for Phase 2 callers).
    worker_id: str | None = Field(default=None, max_length=64)
    fence: int | None = None  # the step lease fence this execution runs under
    queued_at: datetime | None = None  # when the step became ready (queue duration)
    python_only: bool = False  # the run forbids model calls (enforced at runtime)


ExecStatus = Literal["succeeded", "failed", "timed_out", "refused", "cancelled"]


class ExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_id: uuid.UUID
    status: ExecStatus
    output: dict[str, Any] | None = None
    output_digest: str | None = None
    artifact_refs: list[str] = Field(default_factory=list)
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    error_class: ErrorClass | None = None
    error_code: str | None = None
    error_message: str | None = None  # safe text only
    retry_eligible: bool = False
    resource: dict[str, Any] = Field(
        default_factory=dict
    )  # wall_ms, cpu_ms, max_rss_kb (when known)
    side_effects: list[dict[str, Any]] = Field(default_factory=list)
    ai_usage_ids: list[int] = Field(default_factory=list)
    python_only: bool = True
    replayed: bool = False  # True when the idempotency key matched a finished execution


# Phase 3 (graph engine, additive): durable step services for the attempt a handler runs in
# (checkpoints and the side-effect ledger, app/orchestrator/graph_runtime.py). Bound by the
# engine around one graph step attempt; contextvars follow `asyncio.to_thread`, so the
# handler's thread sees them. None outside graph runs.
STEP_SERVICES: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "aureon_step_services", default=None
)
LEDGER_KINDS = frozenset({"artifact", "internal_write", "external_write", "stop"})


@dataclass
class PluginContext:
    """What a handler may see. No database session, no settings, no secrets in Phase 2."""

    execution_id: uuid.UUID
    correlation_id: uuid.UUID
    plugin_ref: str
    side_effects: list[dict[str, Any]] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)

    def record_side_effect(self, kind: str, **detail: Any) -> None:
        self.side_effects.append(
            {"kind": kind[:40], **{k: str(v)[:200] for k, v in detail.items()}}
        )
        # Phase 3: inside a graph step, a side effect with a ledger kind and an explicit
        # `key` is also recorded (committed) in the idempotency ledger.
        svc = STEP_SERVICES.get()
        if svc is not None and kind in LEDGER_KINDS and "key" in detail:
            svc.record(kind, str(detail["key"]), str(detail.get("target", "")))

    # --- Phase 3 step services (graph runs only) ---------------------------------------------

    @property
    def last_checkpoint(self) -> dict[str, Any] | None:
        """The state the previous attempt of this step saved with `checkpoint`, or None."""
        svc = STEP_SERVICES.get()
        return svc.last_checkpoint if svc is not None else None

    def checkpoint(self, state: dict[str, Any]) -> int:
        """Durably save resumable state (fenced: refused once this attempt lost its lease).
        Returns the checkpoint sequence number."""
        svc = STEP_SERVICES.get()
        if svc is None:
            raise PluginError("checkpoint_unavailable", "checkpoints need a graph step")
        seq: int = svc.checkpoint(state)
        return seq

    def side_effect_once(
        self,
        name: str,
        *,
        kind: str,
        perform: Callable[[], dict[str, Any]],
        target: str = "",
        atomic: bool = False,
    ) -> dict[str, Any]:
        """Perform a side effect at most once per step across attempts (ledger key = run +
        step key + `name`). A committed effect returns its recorded result without calling
        `perform`; an effect whose outcome is unknown raises PluginError
        `side_effect_uncertain` (the step becomes `uncertain`). `atomic=True` declares that
        `perform` leaves no effect unless it returns (a missing commit proves it did not
        happen), so a dead attempt's pending entry may be taken over."""
        svc = STEP_SERVICES.get()
        if svc is None:
            raise PluginError("side_effects_unavailable", "the ledger needs a graph step")
        result: dict[str, Any] = svc.side_effect_once(
            name, kind=kind, target=target, perform=perform, atomic=atomic
        )
        return result
