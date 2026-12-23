"""The unified execution policy (Phase 3, docs/platform/PHASE_3_CONTRACTS.md section 4).

One resolution step turns a pinned plugin version + the caller + the run into either an
`ExecutionPolicy` (everything the executor and the sandbox launcher must enforce) or a list
of refusal codes. Eligibility, isolation, resources, network, filesystem, secrets, side
effects, approval, trust, ownership and artifact access are all decided here, in one place,
so no execution path can skip a rule. `app.plugins.registry.check_eligible` (the Phase 2
in-process eligibility) is a thin wrapper over it.

Fail closed: an unknown value, a missing isolation layer, an unmet minimum, an unverified
integrity check or an ungranted secret is a refusal. Nothing is ever downgraded (an untrusted
plugin never runs in-process or with weaker isolation than its trust level requires). Limits
above the platform maximum are lowered to it (the safe direction), never raised.

Refusal codes are stable and returned in a fixed order (`REFUSAL_ORDER`):

| code | when |
|---|---|
| `plugin_revoked` | the version is revoked (terminal) |
| `lifecycle_<state>` | any other non-executable state (draft, validated, ...) |
| `execution_mode_unavailable` | `worker` mode, or a built-in in-process plugin not `inproc` |
| `sandbox_required` | the trust level needs the sandbox but the mode is not `sandbox` |
| `permission_denied` | a declared scope is missing, or a write/stop has no owning user |
| `approval_required` | step approval missing, or a non-builtin version without an approval |
| `python_only_ai_plugin` | a Python-only run and the plugin may use AI |
| `isolation_unavailable` | the sandbox is off or the launcher reports no isolation |
| `isolation_insufficient` | the launcher's isolation is weaker than the trust minimum |
| `artifact_missing` | a non-builtin sandbox version without a bundle |
| `integrity_mismatch` | closure/artifact verification failed, or a sandbox run unverified |
| `network_unavailable` | network access requested (no egress proxy is deployed) |
| `filesystem_denied` | data-root access from the sandbox, or scratch in-process |
| `secret_not_granted` | a secret ref not granted by the version's approval (or in-process) |
| `stop_target_out_of_scope` | a `stop` whose target is not authorized for this owner/run |
| `policy_unknown_value` | any unknown enum, limit key, extra key or malformed value |
"""

from __future__ import annotations

import enum
import hashlib
import json
import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from app.plugins.contract import (
    EXECUTABLE_STATES,
    SECRET_REF_RE,
    CreationMethod,
    ExecutionMode,
    FilesystemAccess,
    Lifecycle,
    NetworkAccess,
    PermissionContext,
    SideEffect,
    Trust,
)

if TYPE_CHECKING:
    from app.models.plugins import PluginVersion


class Isolation(enum.StrEnum):
    inproc = "inproc"  # trusted built-in code in the orchestrator worker process
    runc_hardened = "runc_hardened"  # per-run container: runc + seccomp + caps dropped + cgroups
    runsc = "runsc"  # per-run container on gVisor (user-space kernel)


ISOLATION_RANK: dict[Isolation, int] = {
    Isolation.inproc: 0,
    Isolation.runc_hardened: 1,
    Isolation.runsc: 2,
}

REFUSAL_ORDER: tuple[str, ...] = (
    "plugin_revoked",
    "lifecycle_*",
    "execution_mode_unavailable",
    "sandbox_required",
    "permission_denied",
    "approval_required",
    "python_only_ai_plugin",
    "isolation_unavailable",
    "isolation_insufficient",
    "artifact_missing",
    "integrity_mismatch",
    "network_unavailable",
    "filesystem_denied",
    "secret_not_granted",
    "stop_target_out_of_scope",
    "policy_unknown_value",
)
REFUSAL_CODES: frozenset[str] = frozenset(REFUSAL_ORDER) - {"lifecycle_*"}

# Keys a version row may carry (anything else is an unknown value: refused).
LIMIT_KEYS = frozenset(
    {"timeout_seconds", "max_input_bytes", "max_output_bytes", "memory_mb", "cpu_seconds"}
)
EXTRA_KEYS = frozenset({"cpus", "pids", "tmpfs_mb", "network_hosts"})
DETERMINISM = frozenset({"deterministic", "nondeterministic"})
AI_USAGE = frozenset({"none", "optional", "required"})
HOST_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
# Side effects that act on state the caller must own (the run's user).
OWNED_EFFECTS = frozenset({SideEffect.internal_write, SideEffect.external_write, SideEffect.stop})
# The sandbox protocol's lower bounds (app/sandbox/protocol.py SandboxLimits).
_MIN = {"memory_mb": 16, "pids": 4, "tmpfs_mb": 1, "max_output_bytes": 1024, "cpu_seconds": 1}

Stage = Literal["execute", "compile"]


class PolicySettings(Protocol):
    """The settings resolve_policy reads (app.core.config.Settings satisfies it; read-only)."""

    @property
    def SANDBOX_ENABLED(self) -> bool: ...

    @property
    def SANDBOX_MIN_ISOLATION_UNTRUSTED(self) -> str: ...

    @property
    def SANDBOX_MIN_ISOLATION_REVIEWED(self) -> str: ...

    @property
    def SANDBOX_MAX_MEMORY_MB(self) -> int: ...

    @property
    def SANDBOX_MAX_CPUS(self) -> float: ...

    @property
    def SANDBOX_PIDS_LIMIT(self) -> int: ...

    @property
    def SANDBOX_TMPFS_MB(self) -> int: ...

    @property
    def SANDBOX_MAX_OUTPUT_BYTES(self) -> int: ...


@dataclass(frozen=True, slots=True)
class DefaultPolicySettings:
    """The Settings defaults (for callers without settings: Phase 2 `check_eligible`)."""

    SANDBOX_ENABLED: bool = False
    SANDBOX_MIN_ISOLATION_UNTRUSTED: str = "runsc"
    SANDBOX_MIN_ISOLATION_REVIEWED: str = "runc_hardened"
    SANDBOX_MAX_MEMORY_MB: int = 512
    SANDBOX_MAX_CPUS: float = 1.0
    SANDBOX_PIDS_LIMIT: int = 32
    SANDBOX_TMPFS_MB: int = 64
    SANDBOX_MAX_OUTPUT_BYTES: int = 2_000_000


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    plugin_ref: str
    trust: Trust
    mode: ExecutionMode
    isolation_required: Isolation
    # resources (hard limits in the sandbox; advisory in-process except the wall deadline)
    timeout_seconds: int
    cpu_seconds: int
    cpus: float
    memory_mb: int
    pids: int
    tmpfs_mb: int
    max_output_bytes: int
    # access
    filesystem: FilesystemAccess
    network: NetworkAccess
    network_hosts: tuple[str, ...]
    secrets: frozenset[str]  # names granted (values are fetched by the launcher, never logged)
    # effects and authorization
    side_effect: SideEffect
    approval_required: bool
    owner_user_id: uuid.UUID | None
    artifact_scope: str  # "owner": artifacts readable by the run owner only
    python_only: bool  # no model call may happen while this executes (runtime-enforced)
    extras: dict[str, Any] = field(default_factory=dict)
    # Phase 3 additions (compatible: optional, defaulted).
    # A retry may run without re-checking anything else. False for `stop` (the target is
    # re-checked first) and for non-idempotent plugins.
    retry_eligible: bool = False
    # `stop`: the engine must call authorize_stop_target() for the concrete target before
    # dispatch (resolve_policy at stage="compile" cannot know the target).
    stop_scope_required: bool = False
    # What integrity was verified against (the bundle sha256 / the recorded closure).
    artifact_sha256: str | None = None
    closure_checksum: str | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["secrets"] = sorted(self.secrets)
        d["network_hosts"] = list(self.network_hosts)
        d["owner_user_id"] = str(self.owner_user_id) if self.owner_user_id else None
        return d

    def digest(self) -> str:
        """sha256 of the policy (recorded on the execution: what was enforced)."""
        return hashlib.sha256(
            json.dumps(self.as_dict(), sort_keys=True, default=str).encode()
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    policy: ExecutionPolicy | None
    refusals: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.policy is not None and not self.refusals


def required_isolation(row: Any, settings: PolicySettings) -> Isolation:
    """Minimum isolation for a version. Built-in in-process code: inproc. Anything else runs
    in the sandbox at the minimum its trust level demands."""
    if (
        row.execution_mode in (ExecutionMode.inproc.value, ExecutionMode.worker.value)
        and row.trust == Trust.builtin.value
        and row.creation_method == CreationMethod.builtin.value
    ):
        return Isolation.inproc  # worker: a built-in action the worker dispatches itself
    if row.trust == Trust.untrusted.value:
        return Isolation(settings.SANDBOX_MIN_ISOLATION_UNTRUSTED)
    if row.trust == Trust.reviewed.value:
        return Isolation(settings.SANDBOX_MIN_ISOLATION_REVIEWED)
    return Isolation.runc_hardened  # builtin code that asks for the sandbox


def _int(v: Any) -> int | None:
    """A strict positive int (bools and floats refused)."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    f = float(v)
    return f if math.isfinite(f) and f > 0 else None


def _sorted(refusals: set[str]) -> tuple[str, ...]:
    def key(code: str) -> tuple[int, str]:
        slot = "lifecycle_*" if code.startswith("lifecycle_") else code
        return (REFUSAL_ORDER.index(slot) if slot in REFUSAL_ORDER else len(REFUSAL_ORDER), code)

    return tuple(sorted(refusals, key=key))


def resolve_policy(
    row: PluginVersion | Any,
    permission: PermissionContext,
    *,
    settings: PolicySettings,
    approved: bool = False,
    python_only: bool = False,
    available_isolation: Isolation | None = None,
    granted_secrets: frozenset[str] = frozenset(),
    integrity_ok: bool | None = None,
    stop_target_in_scope: bool | None = None,
    stage: Stage = "execute",
    worker_available: bool = False,
) -> PolicyDecision:
    """Decide whether `row` may execute now for `permission`, and under which policy.

    * `approved`: an ApprovalGate approval for this *step* exists (`orch.step`).
    * `available_isolation`: the strongest isolation the sandbox launcher reports (None when
      no sandbox is configured).
    * `granted_secrets`: secret names the version's own approval granted
      (`registry.granted_secrets`). Default: none.
    * `integrity_ok`: the closure (built-in) or artifact (sandbox) re-verification result;
      None = not checked. A sandbox execution requires True; a built-in is refused only on
      False (a Phase 2 row has no recorded closure until the first Phase 3 sync).
    * `stop_target_in_scope`: `authorize_stop_target()` for the concrete target; required at
      `stage="execute"` for `side_effect=stop`. `stage="compile"` (workflow compile, task
      creation) defers the target and the sandbox integrity checks only; the policy then
      says `stop_scope_required`.
    * `worker_available`: the caller is the orchestrator worker, which dispatches built-in
      `worker`-mode actions (Freefall) itself. Anywhere else `worker` mode is refused
      (`execution_mode_unavailable`, the Phase 2 behaviour).
    """
    refusals: set[str] = set()
    try:
        lifecycle = Lifecycle(row.lifecycle)
        mode = ExecutionMode(row.execution_mode)
        trust = Trust(row.trust)
        side_effect = SideEffect(row.side_effect)
        network = NetworkAccess(row.network)
        filesystem = FilesystemAccess(row.filesystem)
        CreationMethod(row.creation_method)
        need = required_isolation(row, settings)
    except (ValueError, TypeError, AttributeError):
        return PolicyDecision(None, ("policy_unknown_value",))
    if row.determinism not in DETERMINISM or row.ai_usage not in AI_USAGE:
        refusals.add("policy_unknown_value")
    if stage not in ("execute", "compile"):
        refusals.add("policy_unknown_value")

    # --- lifecycle --------------------------------------------------------------------------
    if lifecycle is Lifecycle.revoked:
        refusals.add("plugin_revoked")
    elif lifecycle not in EXECUTABLE_STATES:
        refusals.add(f"lifecycle_{lifecycle.value}")

    # --- authorization: scopes, ownership, approvals ------------------------------------------
    scopes = row.permissions or []
    if not all(isinstance(s, str) for s in scopes):
        refusals.add("policy_unknown_value")
    elif not set(scopes) <= set(permission.scopes):
        refusals.add("permission_denied")
    if side_effect in OWNED_EFFECTS and permission.user_id is None:
        refusals.add("permission_denied")  # writes and stops act for an owning user only
    if row.approval_required and not approved:
        refusals.add("approval_required")
    if trust is not Trust.builtin and getattr(row, "approval_request_id", None) is None:
        # Imported/generated code runs only as a version an admin approved (ApprovalGate).
        refusals.add("approval_required")
    if python_only and row.ai_usage != "none":
        refusals.add("python_only_ai_plugin")

    # --- execution mode, isolation and integrity --------------------------------------------
    artifact_sha = getattr(row, "artifact_sha256", None)
    if mode is ExecutionMode.worker and (not worker_available or need is not Isolation.inproc):
        refusals.add("execution_mode_unavailable")
    elif mode is ExecutionMode.worker:
        if integrity_ok is False:
            refusals.add("integrity_mismatch")
    elif need is Isolation.inproc:
        if mode is not ExecutionMode.inproc:
            refusals.add("execution_mode_unavailable")
        if integrity_ok is False:
            refusals.add("integrity_mismatch")
    else:
        # Sandbox path: never in-process, never weaker than required.
        if mode is not ExecutionMode.sandbox:
            refusals.add("sandbox_required")
        if not settings.SANDBOX_ENABLED or available_isolation is None:
            refusals.add("isolation_unavailable")
        elif ISOLATION_RANK[available_isolation] < ISOLATION_RANK[need]:
            refusals.add("isolation_insufficient")
        if row.creation_method != CreationMethod.builtin.value and not artifact_sha:
            refusals.add("artifact_missing")
        elif integrity_ok is False or (integrity_ok is None and stage == "execute"):
            refusals.add("integrity_mismatch")  # unverified counts as a mismatch

    # --- network and filesystem -------------------------------------------------------------
    extras_raw = getattr(row, "policy", None)
    extras_raw = {} if extras_raw is None else extras_raw
    extras: dict[str, Any] = dict(extras_raw) if isinstance(extras_raw, Mapping) else {}
    if not isinstance(extras_raw, Mapping) or set(extras) - EXTRA_KEYS:
        refusals.add("policy_unknown_value")
    hosts = extras.get("network_hosts", [])
    if not isinstance(hosts, list | tuple) or not all(
        isinstance(h, str) and HOST_RE.match(h) for h in hosts
    ):
        refusals.add("policy_unknown_value")
        hosts = []
    if network is NetworkAccess.allowlist:
        # Phase 3: no egress proxy is deployed, so network access cannot be granted safely.
        refusals.add("network_unavailable")
    elif hosts:
        refusals.add("policy_unknown_value")  # hosts without network access: inconsistent
    if filesystem is FilesystemAccess.read_data_root and need is not Isolation.inproc:
        refusals.add("filesystem_denied")
    if filesystem is FilesystemAccess.scratch and need is Isolation.inproc:
        refusals.add("filesystem_denied")  # in-process code gets no scratch directory

    # --- secrets ----------------------------------------------------------------------------
    secret_refs = list(row.secret_refs or [])
    if not all(isinstance(s, str) and SECRET_REF_RE.match(s) for s in secret_refs):
        refusals.add("policy_unknown_value")
        secret_refs = []
    if secret_refs and (need is Isolation.inproc or not set(secret_refs) <= set(granted_secrets)):
        refusals.add("secret_not_granted")

    # --- side effects -----------------------------------------------------------------------
    if side_effect is SideEffect.stop and stage == "execute" and stop_target_in_scope is not True:
        refusals.add("stop_target_out_of_scope")

    # --- resources --------------------------------------------------------------------------
    limits_raw = row.limits if row.limits is not None else {}
    limits: dict[str, Any] = dict(limits_raw) if isinstance(limits_raw, Mapping) else {}
    if not isinstance(limits_raw, Mapping) or set(limits) - LIMIT_KEYS:
        refusals.add("policy_unknown_value")
    timeout = _int(row.timeout_seconds)
    if timeout is None or timeout > 900:
        refusals.add("policy_unknown_value")
        timeout = 1
    values: dict[str, int] = {}
    for key, default in (
        ("cpu_seconds", timeout),
        ("memory_mb", 256),
        ("max_output_bytes", settings.SANDBOX_MAX_OUTPUT_BYTES),
    ):
        got = _int(limits.get(key, default))
        if got is None or got < _MIN.get(key, 1):
            refusals.add("policy_unknown_value")
            got = _MIN.get(key, 1)
        values[key] = got
    for key in ("timeout_seconds", "max_input_bytes"):
        if key in limits and _int(limits[key]) is None:
            refusals.add("policy_unknown_value")
    cpus = _num(extras.get("cpus", settings.SANDBOX_MAX_CPUS))
    pids = _int(extras.get("pids", settings.SANDBOX_PIDS_LIMIT))
    tmpfs = _int(extras.get("tmpfs_mb", settings.SANDBOX_TMPFS_MB))
    if cpus is None or pids is None or pids < _MIN["pids"] or tmpfs is None:
        refusals.add("policy_unknown_value")
        cpus, pids, tmpfs = cpus or 0.1, max(pids or 0, _MIN["pids"]), tmpfs or 1

    retry_ok = bool(row.retry_eligible) and bool(row.idempotent)
    policy = ExecutionPolicy(
        plugin_ref=f"{row.plugin_id}@{row.version}",
        trust=trust,
        mode=mode,
        isolation_required=need,
        timeout_seconds=timeout,
        cpu_seconds=min(values["cpu_seconds"], 900),
        cpus=min(cpus, settings.SANDBOX_MAX_CPUS),
        memory_mb=min(values["memory_mb"], settings.SANDBOX_MAX_MEMORY_MB),
        pids=min(pids, settings.SANDBOX_PIDS_LIMIT),
        tmpfs_mb=min(tmpfs, settings.SANDBOX_TMPFS_MB),
        max_output_bytes=min(values["max_output_bytes"], settings.SANDBOX_MAX_OUTPUT_BYTES),
        filesystem=filesystem,
        network=network,
        network_hosts=tuple(sorted(hosts)),
        secrets=frozenset(secret_refs) & frozenset(granted_secrets),
        side_effect=side_effect,
        approval_required=bool(row.approval_required),
        owner_user_id=permission.user_id,
        artifact_scope="owner",
        python_only=python_only,
        extras=extras,
        retry_eligible=retry_ok and side_effect is not SideEffect.stop,
        stop_scope_required=side_effect is SideEffect.stop,
        artifact_sha256=artifact_sha,
        closure_checksum=getattr(row, "closure_checksum", None),
    )
    ordered = _sorted(refusals)
    return PolicyDecision(policy if not ordered else None, ordered)


__all__ = [
    "ISOLATION_RANK",
    "REFUSAL_CODES",
    "REFUSAL_ORDER",
    "DefaultPolicySettings",
    "ExecutionPolicy",
    "Isolation",
    "PolicyDecision",
    "PolicySettings",
    "required_isolation",
    "resolve_policy",
]
