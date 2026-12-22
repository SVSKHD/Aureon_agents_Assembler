"""Plugin registry service over plugins.plugins / plugins.plugin_versions
(docs/platform/PLUGIN_REGISTRY.md).

* `sync_catalogue` registers specs idempotently and safely under concurrency: every row is
  written with INSERT … ON CONFLICT DO NOTHING, then the stored checksum is compared. A new
  (id, version) is inserted; the same checksum is a no-op; a different checksum is refused with
  `VersionConflict` and the stored row is never touched (the DB trigger would refuse anyway).
* Built-ins (`trust=builtin`, in-process, with a handler) are `active` on first registration,
  with their declared test_refs as evidence. Everything else (imported / AI-generated /
  describe-only) registers as `draft`.
* `transition` moves a version along `LIFECYCLE_MOVES` and writes the audit trail
  (`plugin_lifecycle_<to>`). `revoked` is terminal (service + trigger).
* `check_eligible` says why a version may not execute now. Version resolution is by exact pin
  only; `latest_active` exists for display and is never used by execution.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plugins import Plugin, PluginVersion
from app.plugins.catalogue import Catalogue
from app.plugins.contract import (
    EXECUTABLE_STATES,
    LIFECYCLE_MOVES,
    SEMVER_RE,
    CreationMethod,
    ExecutionMode,
    Lifecycle,
    PermissionContext,
    PluginSpec,
    Trust,
    source_checksum,
)
from app.services import audit
from app.services.audit import ClientInfo


class RegistryError(Exception):
    """A registry request that cannot proceed; `status` is the HTTP status to answer with."""

    status = 422

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class NotFound(RegistryError):
    status = 404


class IllegalLifecycleMove(RegistryError):
    status = 409


@dataclass
class SyncReport:
    inserted: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


class VersionConflict(RegistryError):
    status = 409

    def __init__(self, refs: list[str], report: SyncReport) -> None:
        super().__init__("version_conflict", f"published versions changed: {', '.join(refs)}")
        self.refs = refs
        self.report = report


def semver_key(version: str) -> tuple[int, int, int]:
    m = SEMVER_RE.match(version)
    if not m:
        return (-1, -1, -1)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_builtin_executable(spec: PluginSpec) -> bool:
    return (
        spec.security.trust is Trust.builtin
        and spec.provenance.creation_method is CreationMethod.builtin
        and spec.execution_mode is ExecutionMode.inproc
        and spec.handler is not None
    )


def version_row_values(spec: PluginSpec, *, checksum: str, now: datetime) -> dict[str, Any]:
    builtin = is_builtin_executable(spec)
    schemas = spec.schemas()
    lim = spec.limits
    return {
        "plugin_id": spec.plugin_id,
        "version": spec.version,
        "checksum": checksum,
        "input_schema": schemas["input"],
        "output_schema": schemas["output"],
        "config_schema": schemas["config"],
        "determinism": spec.determinism.value,
        "idempotent": spec.idempotent,
        "retry_eligible": spec.retry_eligible,
        "side_effect": spec.side_effect.value,
        "execution_mode": spec.execution_mode.value,
        "timeout_seconds": lim.timeout_seconds,
        "limits": {
            "timeout_seconds": lim.timeout_seconds,
            "max_input_bytes": lim.max_input_bytes,
            "max_output_bytes": lim.max_output_bytes,
            "memory_mb": lim.memory_mb,
            "cpu_seconds": lim.cpu_seconds,
        },
        "permissions": sorted(spec.security.permissions),
        "network": spec.security.network.value,
        "filesystem": spec.security.filesystem.value,
        "secret_refs": sorted(spec.security.secret_refs),
        "approval_required": spec.security.approval_required,
        "trust": spec.security.trust.value,
        "creation_method": spec.provenance.creation_method.value,
        "source_ref": spec.provenance.source_ref[:300],
        "wraps": spec.provenance.wraps,
        "dependencies": [list(d) for d in spec.provenance.dependencies],
        "test_refs": list(spec.provenance.test_refs),
        "ai_usage": spec.ai_usage,
        "replaces_ai_purpose": spec.replaces_ai_purpose,
        "created_at": now,
        "lifecycle": (Lifecycle.active if builtin else Lifecycle.draft).value,
        "lifecycle_changed_at": now,
        "lifecycle_changed_by": "system:registration",
        "lifecycle_reason": "builtin registration" if builtin else "registered for review",
        "test_evidence": (
            {"kind": "declared_test_refs", "test_refs": list(spec.provenance.test_refs)}
            if builtin
            else {}
        ),
    }


async def sync_catalogue(
    db: AsyncSession,
    specs: list[PluginSpec],
    *,
    actor: str,
    client: ClientInfo | None = None,
    now: datetime | None = None,
) -> SyncReport:
    """Register `specs`. Leaves committing to the caller. Raises VersionConflict (after every
    other spec was processed; its `.report` says what was inserted) when a published version's
    checksum differs; raises DuplicatePluginVersion for a repeated (id, version)."""
    cat = Catalogue(specs)  # duplicate (id, version) check
    now = now or datetime.now(UTC)
    client = client or ClientInfo()
    report = SyncReport()
    for spec in cat.specs():
        checksum = source_checksum(spec)
        await db.execute(
            pg_insert(Plugin)
            .values(
                id=spec.plugin_id,
                name=spec.name,
                description=spec.description,
                category=spec.category.value,
                capabilities=sorted(spec.capabilities),
                tags=sorted(spec.tags),
                author=spec.provenance.author[:120],
                creation_method=spec.provenance.creation_method.value,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        inserted = (
            await db.execute(
                pg_insert(PluginVersion)
                .values(**version_row_values(spec, checksum=checksum, now=now))
                .on_conflict_do_nothing(constraint="uq_plugin_versions_plugin_version")
                .returning(PluginVersion.id)
            )
        ).first()
        if inserted is None:
            stored = await db.scalar(
                select(PluginVersion.checksum).where(
                    PluginVersion.plugin_id == spec.plugin_id,
                    PluginVersion.version == spec.version,
                )
            )
            if stored == checksum:
                report.unchanged.append(spec.ref)
            else:
                report.conflicts.append(spec.ref)
                audit.record(
                    db,
                    "plugin_version_conflict",
                    client,
                    details={"plugin": spec.ref, "actor": actor[:64]},
                )
            continue
        report.inserted.append(spec.ref)
        await _refresh_identity(db, spec, now)
        lifecycle = Lifecycle.active if is_builtin_executable(spec) else Lifecycle.draft
        audit.record(
            db,
            f"plugin_lifecycle_{lifecycle.value}",
            client,
            details={
                "plugin": spec.ref,
                "from": None,
                "to": lifecycle.value,
                "checksum": checksum,
                "trust": spec.security.trust.value,
                "reason": "registration",
                "actor": actor[:64],
            },
        )
    if report.conflicts:
        raise VersionConflict(report.conflicts, report)
    return report


async def _refresh_identity(db: AsyncSession, spec: PluginSpec, now: datetime) -> None:
    """The plugin row shows the identity of its highest registered version."""
    versions = (
        await db.scalars(
            select(PluginVersion.version).where(PluginVersion.plugin_id == spec.plugin_id)
        )
    ).all()
    if max(versions, key=semver_key, default=spec.version) != spec.version:
        return
    await db.execute(
        update(Plugin)
        .where(Plugin.id == spec.plugin_id)
        .values(
            name=spec.name,
            description=spec.description,
            category=spec.category.value,
            capabilities=sorted(spec.capabilities),
            tags=sorted(spec.tags),
            updated_at=now,
        )
    )


# --- lifecycle --------------------------------------------------------------------------------


async def get_version(db: AsyncSession, plugin_id: str, version: str) -> PluginVersion | None:
    row: PluginVersion | None = await db.scalar(
        select(PluginVersion).where(
            PluginVersion.plugin_id == plugin_id, PluginVersion.version == version
        )
    )
    return row


async def transition(
    db: AsyncSession,
    plugin_id: str,
    version: str,
    to: Lifecycle,
    *,
    actor: str,
    reason: str,
    actor_user_id: uuid.UUID | None = None,
    client: ClientInfo | None = None,
    test_evidence: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> PluginVersion:
    now = now or datetime.now(UTC)
    row: PluginVersion | None = await db.scalar(
        select(PluginVersion)
        .where(PluginVersion.plugin_id == plugin_id, PluginVersion.version == version)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise NotFound("not_found", "no such plugin version")
    src = Lifecycle(row.lifecycle)
    if src is Lifecycle.revoked:
        raise IllegalLifecycleMove("revoked_terminal", "a revoked version never changes")
    if to not in LIFECYCLE_MOVES[src]:
        raise IllegalLifecycleMove("illegal_lifecycle_move", f"{src.value} -> {to.value}")
    if to is Lifecycle.active and not (row.test_evidence or test_evidence):
        raise IllegalLifecycleMove("no_test_evidence", "activation needs recorded test evidence")
    row.lifecycle = to.value
    row.lifecycle_changed_at = now
    row.lifecycle_changed_by = actor[:64]
    row.lifecycle_reason = reason[:300] or None
    if test_evidence is not None:
        row.test_evidence = test_evidence
    await db.flush()
    audit.record(
        db,
        f"plugin_lifecycle_{to.value}",
        client or ClientInfo(),
        actor_user_id=actor_user_id,
        details={
            "plugin": f"{plugin_id}@{version}",
            "from": src.value,
            "to": to.value,
            "reason": reason[:300],
            "actor": actor[:64],
        },
    )
    return row


# --- eligibility ------------------------------------------------------------------------------


def check_eligible(
    row: PluginVersion, permission: PermissionContext, *, approved: bool = False
) -> list[str]:
    """Reasons this version may not execute for `permission` now ([] = eligible). Codes:
    `lifecycle_<state>`, `execution_mode_unavailable`, `permission_denied`, `approval_required`
    (Phase 2 has no plugin approval flow, so it always refuses), `untrusted`,
    `trust_not_builtin`, `creation_method_not_builtin`.

    Defense in depth: Phase 2 executes only built-in code in-process, so a `reviewed`
    (imported/generated) or non-builtin-created version is refused even if its other fields
    would allow it. Phase 3's sandbox is where those run."""
    reasons: list[str] = []
    if Lifecycle(row.lifecycle) not in EXECUTABLE_STATES:
        reasons.append(f"lifecycle_{row.lifecycle}")
    if row.execution_mode != ExecutionMode.inproc.value:
        reasons.append("execution_mode_unavailable")
    if not set(row.permissions or []) <= set(permission.scopes):
        reasons.append("permission_denied")
    if row.approval_required and not approved:
        reasons.append("approval_required")
    if row.trust == Trust.untrusted.value:
        reasons.append("untrusted")
    elif row.trust != Trust.builtin.value:
        reasons.append("trust_not_builtin")
    if row.creation_method != CreationMethod.builtin.value:
        reasons.append("creation_method_not_builtin")
    return reasons


# --- versions (display only) ------------------------------------------------------------------


async def list_versions(db: AsyncSession, plugin_id: str) -> list[PluginVersion]:
    rows = list(await db.scalars(select(PluginVersion).where(PluginVersion.plugin_id == plugin_id)))
    return sorted(rows, key=lambda r: semver_key(r.version), reverse=True)


def latest_active(rows: list[PluginVersion]) -> str | None:
    """The highest `active` version, for display. Execution never resolves "latest"."""
    active = [r.version for r in rows if r.lifecycle == Lifecycle.active.value]
    return max(active, key=semver_key) if active else None


def parse_ref(ref: str) -> tuple[str, str]:
    """`<plugin_id>@<MAJOR.MINOR.PATCH>` -> (id, version). Ranges and "latest" are refused."""
    plugin_id, sep, version = ref.partition("@")
    if not sep or not plugin_id or not SEMVER_RE.match(version):
        raise RegistryError("bad_plugin_ref", "plugin refs pin an exact version: id@x.y.z")
    return plugin_id, version
