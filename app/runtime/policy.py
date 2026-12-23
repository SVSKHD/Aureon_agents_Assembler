"""The unified execution policy (Phase 3, docs/platform/PHASE_3_CONTRACTS.md section 4).

One resolution step turns a pinned plugin version + the caller + the run into either an
`ExecutionPolicy` (everything the executor and the sandbox launcher must enforce) or a list
of refusal codes. Eligibility, isolation, resources, network, secrets, side effects,
approval, trust, ownership and artifact access are all decided here, in one place, so no
execution path can skip a rule.

Fail closed: an unknown value, a missing isolation layer or an unmet minimum is a refusal.
Nothing is ever downgraded (an untrusted plugin never runs in-process or with weaker
isolation than its trust level requires).
"""

from __future__ import annotations

import enum
import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from app.plugins.contract import (
    EXECUTABLE_STATES,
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
    from app.core.config import Settings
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


def required_isolation(row: PluginVersion, settings: Settings) -> Isolation:
    """Minimum isolation for a version. Built-in in-process code: inproc. Anything else runs
    in the sandbox at the minimum its trust level demands."""
    if (
        row.execution_mode == ExecutionMode.inproc.value
        and row.trust == Trust.builtin.value
        and row.creation_method == CreationMethod.builtin.value
    ):
        return Isolation.inproc
    if row.trust == Trust.untrusted.value:
        return Isolation(settings.SANDBOX_MIN_ISOLATION_UNTRUSTED)
    if row.trust == Trust.reviewed.value:
        return Isolation(settings.SANDBOX_MIN_ISOLATION_REVIEWED)
    return Isolation.runc_hardened  # builtin code that asks for the sandbox


def resolve_policy(
    row: PluginVersion,
    permission: PermissionContext,
    *,
    settings: Settings,
    approved: bool = False,
    python_only: bool = False,
    available_isolation: Isolation | None = None,
) -> PolicyDecision:
    """Decide whether `row` may execute now for `permission`, and under which policy.

    `available_isolation`: the strongest isolation the sandbox launcher reports (None when
    no sandbox is configured). `approved`: an ApprovalGate approval for this step exists.
    Refusal codes are stable (see PHASE_3_CONTRACTS.md section 4)."""
    refusals: list[str] = []
    try:
        lifecycle = Lifecycle(row.lifecycle)
        mode = ExecutionMode(row.execution_mode)
        trust = Trust(row.trust)
        side_effect = SideEffect(row.side_effect)
        network = NetworkAccess(row.network)
        filesystem = FilesystemAccess(row.filesystem)
    except ValueError:
        return PolicyDecision(None, ("policy_unknown_value",))

    if lifecycle not in EXECUTABLE_STATES:
        refusals.append(f"lifecycle_{row.lifecycle}")
    if not set(row.permissions or []) <= set(permission.scopes):
        refusals.append("permission_denied")
    if row.approval_required and not approved:
        refusals.append("approval_required")
    if python_only and row.ai_usage != "none":
        refusals.append("python_only_ai_plugin")

    need = required_isolation(row, settings)
    if mode is ExecutionMode.worker:
        refusals.append("execution_mode_unavailable")
    elif need is Isolation.inproc:
        if mode is not ExecutionMode.inproc:
            refusals.append("execution_mode_unavailable")
    else:
        # Sandbox path: never in-process, never weaker than required.
        if mode is not ExecutionMode.sandbox:
            refusals.append("sandbox_required")
        if not settings.SANDBOX_ENABLED or available_isolation is None:
            refusals.append("isolation_unavailable")
        elif ISOLATION_RANK[available_isolation] < ISOLATION_RANK[need]:
            refusals.append("isolation_insufficient")
        if row.creation_method != CreationMethod.builtin.value and not row.artifact_sha256:
            refusals.append("artifact_missing")

    if network is NetworkAccess.allowlist:
        # Phase 3: no egress proxy is deployed, so network access cannot be granted safely.
        refusals.append("network_unavailable")
    if filesystem is FilesystemAccess.read_data_root and need is not Isolation.inproc:
        refusals.append("filesystem_denied")

    limits = dict(row.limits or {})
    extras = dict(row.policy or {})
    policy = ExecutionPolicy(
        plugin_ref=f"{row.plugin_id}@{row.version}",
        trust=trust,
        mode=mode,
        isolation_required=need,
        timeout_seconds=int(row.timeout_seconds),
        cpu_seconds=int(limits.get("cpu_seconds", row.timeout_seconds)),
        cpus=min(float(extras.get("cpus", settings.SANDBOX_MAX_CPUS)), settings.SANDBOX_MAX_CPUS),
        memory_mb=min(int(limits.get("memory_mb", 256)), settings.SANDBOX_MAX_MEMORY_MB),
        pids=min(int(extras.get("pids", settings.SANDBOX_PIDS_LIMIT)), settings.SANDBOX_PIDS_LIMIT),
        tmpfs_mb=min(
            int(extras.get("tmpfs_mb", settings.SANDBOX_TMPFS_MB)), settings.SANDBOX_TMPFS_MB
        ),
        max_output_bytes=min(
            int(limits.get("max_output_bytes", settings.SANDBOX_MAX_OUTPUT_BYTES)),
            settings.SANDBOX_MAX_OUTPUT_BYTES,
        ),
        filesystem=filesystem,
        network=network,
        network_hosts=tuple(sorted(extras.get("network_hosts", []))),
        secrets=frozenset(row.secret_refs or []),
        side_effect=side_effect,
        approval_required=bool(row.approval_required),
        owner_user_id=permission.user_id,
        artifact_scope="owner",
        python_only=python_only,
        extras=extras,
    )
    return PolicyDecision(policy if not refusals else None, tuple(refusals))


__all__ = [
    "ISOLATION_RANK",
    "ExecutionPolicy",
    "Isolation",
    "PolicyDecision",
    "required_isolation",
    "resolve_policy",
]
