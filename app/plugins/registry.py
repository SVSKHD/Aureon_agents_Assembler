"""Plugin registry service over plugins.plugins / plugins.plugin_versions
(docs/platform/PLUGIN_REGISTRY.md; Phase 3: PHASE_3_CONTRACTS.md sections 2, 4 and 8).

* `sync_catalogue` registers specs idempotently and safely under concurrency: every row is
  written with INSERT ... ON CONFLICT DO NOTHING, then the stored checksum is compared. A new
  (id, version) is inserted; the same checksum is a no-op; a different checksum is refused with
  `VersionConflict` and the stored row is never touched (the DB trigger would refuse anyway).
  Phase 3: it records each built-in's *closure checksum* once (NULL -> value, app/plugins/
  closure.py); a later closure mismatch makes that version non-executable
  (`integrity_mismatch`) and is audited as `plugin_version_conflict`, never fatal.
* Built-ins (`trust=builtin`, in-process, with a handler) are `active` on first registration,
  with their declared test_refs as evidence. Everything else registers as `draft`. A
  describe-only sandbox spec (no code) is recorded with a content-addressed description
  bundle (0045 requires an artifact for every non-builtin sandbox version); it can never
  validate, so it can never activate.
* The Phase 3 lifecycle (draft -> validated -> pending_approval -> approved -> active ->
  disabled / deprecated; revoked terminal) goes through gates that every path shares,
  because they live in `transition`:
  - `validated` needs passing validation evidence (app/plugins/validation.py);
  - `pending_approval` needs an open ApprovalGate request (kind `plugin.version`);
  - `approved` is set only by that request's executor, after the gate's quorum, re-auth
    and artifact drift check;
  - `active` (imported/generated) needs: passing evidence (schema, dependencies, security,
    integrity, tests), the executed approval bound to that exact evidence digest and
    artifact, and the artifact re-hashing to its sha256 now.
* `check_eligible` is the Phase 2 in-process eligibility, now a thin wrapper over
  `app.runtime.policy.resolve_policy` (same codes for Phase 2 callers). Version resolution
  is by exact pin only; `latest_active` exists for display and is never used by execution.
* Revocation: new executions are refused (`plugin_revoked`); running ones follow
  `RevocationStatus.running_action`; runs with a running execution get a `plugin_revoked`
  trace event.
* `authorize_stop_target`: the scope check of the `stop` side-effect class (Freefall
  cancellation, P2-D5).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.plugins import Plugin, PluginArtifact, PluginExecution, PluginVersion
from app.plugins import closure as closure_mod
from app.plugins import validation
from app.plugins.catalogue import Catalogue
from app.plugins.contract import (
    LIFECYCLE_MOVES,
    SEMVER_RE,
    CreationMethod,
    ExecutionMode,
    Lifecycle,
    PermissionContext,
    PluginSpec,
    SideEffect,
    Trust,
    source_checksum,
)
from app.runtime.policy import (
    DefaultPolicySettings,
    Isolation,
    PolicySettings,
    required_isolation,
    resolve_policy,
)
from app.services import audit
from app.services.audit import ClientInfo

log = get_logger("plugins.registry")

APPROVAL_KIND = "plugin.version"
REVOKE_CATEGORIES = ("security", "defect", "superseded", "other")
RevokeCategory = Literal["security", "defect", "superseded", "other"]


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
    # Phase 3: closure checksums recorded now (NULL -> value), and versions whose closure
    # differs from the recorded one or from the lock (non-executable, not fatal).
    closures_recorded: list[str] = field(default_factory=list)
    integrity_mismatches: list[str] = field(default_factory=list)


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


def is_builtin_row(row: Any) -> bool:
    return bool(
        row.trust == Trust.builtin.value and row.creation_method == CreationMethod.builtin.value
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


# --- closures ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClosureVerdict:
    current: str | None  # this process's closure checksum (None: no in-process handler)
    record: str | None  # the value sync may record (None: do not record)
    problem: str | None  # lock_mismatch | unlocked | dependency_drift | None


def closure_verdict(spec: PluginSpec) -> ClosureVerdict:
    """What sync records for `spec`. In the lock with the same code: record (even when the
    installed third-party versions differ from the lock: the recorded value includes the
    real ones). In the lock with different code: never record (the version would run code
    that was not reviewed under that version: non-executable). Not in the lock (test
    catalogues): record the computed value."""
    c = closure_mod.closure_for_spec(spec)
    if c is None:
        return ClosureVerdict(None, None, None)
    # The recorded/compared value is the *code* checksum: dependency drift (a rebuilt image
    # with other third-party or Python versions) is reported, never a refusal, because the
    # recorded value is immutable and a refusal would disable every built-in at once.
    code = c.code_checksum
    entry = closure_mod.locked_entry(spec.ref)
    if entry is None:
        return ClosureVerdict(code, code, "unlocked")
    if not closure_mod.code_matches_lock(c, entry):
        return ClosureVerdict(code, None, "lock_mismatch")
    drift = "dependency_drift" if c.checksum != entry.get("closure_checksum") else None
    return ClosureVerdict(code, code, drift)


def builtin_integrity(row: Any, spec: PluginSpec | None = None) -> bool | None:
    """Closure verification of an in-process version against this process's code: False
    when the code differs from the lock or from the recorded closure; None when there is
    nothing to compare (no catalogue handler, or a row with no recorded closure that is not
    in the lock)."""
    if spec is None:
        from app.plugins import catalogue as catalogue_mod

        spec = catalogue_mod.current().get(row.plugin_id, row.version)
    if spec is None or spec.handler is None:
        return None
    try:
        verdict = closure_verdict(spec)
    except closure_mod.ClosureError:
        return False
    if verdict.problem == "lock_mismatch":
        return False
    recorded = getattr(row, "closure_checksum", None)
    if recorded is not None:
        return bool(recorded == verdict.current)
    return None


async def _record_artifact(db: AsyncSession, b: validation.Bundle, *, actor: str) -> str:
    data = b.to_bytes()
    sha = hashlib.sha256(data).hexdigest()
    await db.execute(
        pg_insert(PluginArtifact)
        .values(
            sha256=sha,
            kind="bundle",
            content=data,
            size_bytes=len(data),
            manifest=b.stored_manifest(),
            created_by=actor[:64],
        )
        .on_conflict_do_nothing(index_elements=["sha256"])
    )
    return sha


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
        values = version_row_values(spec, checksum=checksum, now=now)
        # A describe-only sandbox spec has no artifact: resolve_policy refuses it
        # (`artifact_missing`); imports carry their bundle (import_bundle).
        try:
            verdict = closure_verdict(spec)
        except closure_mod.ClosureError:
            verdict = ClosureVerdict(None, None, "lock_mismatch")
        if verdict.record is not None:
            values["closure_checksum"] = verdict.record
        inserted = (
            await db.execute(
                pg_insert(PluginVersion)
                .values(**values)
                .on_conflict_do_nothing(constraint="uq_plugin_versions_plugin_version")
                .returning(PluginVersion.id)
            )
        ).first()
        if inserted is None:
            stored = (
                await db.execute(
                    select(PluginVersion.checksum, PluginVersion.closure_checksum).where(
                        PluginVersion.plugin_id == spec.plugin_id,
                        PluginVersion.version == spec.version,
                    )
                )
            ).one()
            if stored.checksum == checksum:
                report.unchanged.append(spec.ref)
                await _sync_closure(db, spec, stored.closure_checksum, verdict, report, client)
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
        if verdict.record is not None:
            report.closures_recorded.append(spec.ref)
        elif verdict.problem == "lock_mismatch":
            _closure_conflict(db, spec, client, "closure differs from catalogue.lock.json")
            report.integrity_mismatches.append(spec.ref)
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


def _closure_conflict(db: AsyncSession, spec: PluginSpec, client: ClientInfo, why: str) -> None:
    log.error("plugin_version_conflict", plugin=spec.ref, reason="closure", detail=why)
    audit.record(
        db,
        "plugin_version_conflict",
        client,
        details={"plugin": spec.ref, "kind": "closure", "reason": why[:120]},
    )


async def _sync_closure(
    db: AsyncSession,
    spec: PluginSpec,
    stored: str | None,
    verdict: ClosureVerdict,
    report: SyncReport,
    client: ClientInfo,
) -> None:
    if verdict.current is None:
        return
    if verdict.problem == "lock_mismatch":
        report.integrity_mismatches.append(spec.ref)
        _closure_conflict(db, spec, client, "closure differs from catalogue.lock.json")
        return
    if verdict.problem == "dependency_drift":
        # same reviewed code, other third-party/Python versions than the lock: executable,
        # but visible (CI's `--check-distributions` fails until the lock is refreshed)
        log.warning("plugin_dependency_drift", plugin=spec.ref)
    if stored is None and verdict.record is not None:
        # NULL -> value once (the trigger refuses any later change). Concurrent syncs: the
        # WHERE keeps the first writer's value; a second identical write changes nothing.
        res = await db.execute(
            update(PluginVersion)
            .where(
                PluginVersion.plugin_id == spec.plugin_id,
                PluginVersion.version == spec.version,
                PluginVersion.closure_checksum.is_(None),
            )
            .values(closure_checksum=verdict.record)
        )
        if res.rowcount:  # type: ignore[attr-defined]
            report.closures_recorded.append(spec.ref)
        return
    if stored is not None and stored != verdict.current:
        report.integrity_mismatches.append(spec.ref)
        _closure_conflict(db, spec, client, "closure differs from the recorded closure")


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


async def _locked_version(db: AsyncSession, plugin_id: str, version: str) -> PluginVersion:
    row: PluginVersion | None = await db.scalar(
        select(PluginVersion)
        .where(PluginVersion.plugin_id == plugin_id, PluginVersion.version == version)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise NotFound("not_found", "no such plugin version")
    return row


async def artifact_content(db: AsyncSession, sha: str | None) -> bytes | None:
    if not sha:
        return None
    content = await db.scalar(select(PluginArtifact.content).where(PluginArtifact.sha256 == sha))
    return bytes(content) if content is not None else None


async def activation_problems(db: AsyncSession, row: PluginVersion) -> list[str]:
    """Why an imported/generated version may not become active now ([] = it may). Every
    requirement at once: schema, dependency, security, integrity and test checks passed
    (validation evidence), an executed ApprovalGate approval of this version bound to that
    evidence and artifact, and the artifact re-hashing to its sha256 now."""
    from app.models.approvals import ApprovalRequest

    problems = validation.evidence_problems(row, row.test_evidence)
    ref = f"{row.plugin_id}@{row.version}"
    req = (
        await db.get(ApprovalRequest, row.approval_request_id) if row.approval_request_id else None
    )
    if req is None:
        problems.append("no approval request")
    else:
        payload = req.payload or {}
        if req.kind != APPROVAL_KIND or req.target != ref:
            problems.append("the approval is for another operation")
        if req.status != "executed":
            problems.append(f"the approval is {req.status}")
        if req.received_approvals < req.required_approvals:
            problems.append("the approval quorum was not reached")
        if payload.get("evidence_digest") != (row.test_evidence or {}).get("digest"):
            problems.append("the approval was for other validation evidence")
        if payload.get("artifact_sha256") != row.artifact_sha256:
            problems.append("the approval was for another artifact")
    content = await artifact_content(db, row.artifact_sha256)
    if content is None:
        problems.append("artifact missing")
    elif hashlib.sha256(content).hexdigest() != row.artifact_sha256:
        problems.append("artifact integrity mismatch")
    return problems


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
    approval_request_id: uuid.UUID | None = None,
) -> PluginVersion:
    """Move a version along LIFECYCLE_MOVES, through the gates of the module docstring.
    Every path (API, approval executor, validation, tests) goes through here."""
    now = now or datetime.now(UTC)
    row = await _locked_version(db, plugin_id, version)
    src = Lifecycle(row.lifecycle)
    if src is Lifecycle.revoked:
        raise IllegalLifecycleMove("revoked_terminal", "a revoked version never changes")
    if to not in LIFECYCLE_MOVES[src]:
        raise IllegalLifecycleMove("illegal_lifecycle_move", f"{src.value} -> {to.value}")
    builtin = is_builtin_row(row)
    evidence = test_evidence if test_evidence is not None else row.test_evidence
    # draft -> validated needs passing evidence. pending_approval -> validated is the
    # rollback of an approval that ended without approving: request_approval re-checks the
    # evidence before any new request, so a drifted version cannot advance from there.
    if to is Lifecycle.validated and not builtin and src is Lifecycle.draft:
        problems = validation.evidence_problems(row, evidence)
        if problems:
            raise IllegalLifecycleMove("validation_required", "; ".join(problems[:5]))
    if to is Lifecycle.pending_approval and row.approval_request_id is None:
        raise IllegalLifecycleMove("approval_request_missing", "file an approval request first")
    if to is Lifecycle.approved and (
        approval_request_id is None or approval_request_id != row.approval_request_id
    ):
        raise IllegalLifecycleMove(
            "approval_required", "only an executed plugin.version approval approves a version"
        )
    if to is Lifecycle.active:
        if not (row.test_evidence or test_evidence):
            raise IllegalLifecycleMove(
                "no_test_evidence", "activation needs recorded test evidence"
            )
        if not builtin:
            problems = await activation_problems(db, row)
            if problems:
                raise IllegalLifecycleMove("activation_refused", "; ".join(problems[:8]))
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
            **({"approval_id": str(approval_request_id)} if approval_request_id else {}),
        },
    )
    return row


# --- validation, approval, activation, revocation ---------------------------------------------


async def validate(
    db: AsyncSession,
    plugin_id: str,
    version: str,
    *,
    ctx: validation.ValidationContext,
    actor: str,
    actor_user_id: uuid.UUID | None = None,
    client: ClientInfo | None = None,
) -> tuple[PluginVersion, dict[str, Any]]:
    """Run the validation pipeline and record its evidence. Passing moves a draft to
    `validated`; failing moves a validated version back to `draft`. The sandbox tests run
    without an open transaction; the result is written only if the version is unchanged."""
    from app.plugins import catalogue as catalogue_mod

    row = await get_version(db, plugin_id, version)
    if row is None:
        raise NotFound("not_found", "no such plugin version")
    if row.lifecycle not in (Lifecycle.draft.value, Lifecycle.validated.value):
        raise IllegalLifecycleMove(
            "not_validatable", f"a {row.lifecycle} version is not re-validated"
        )
    if is_builtin_row(row):
        evidence = validation.validate_builtin_version(
            row, catalogue_mod.current().get(plugin_id, version)
        )
    else:
        content = await artifact_content(db, row.artifact_sha256)
        await db.commit()  # no transaction stays open while the sandbox runs the tests
        evidence = await validation.validate_sandbox_version(row, content, ctx)
    row = await _locked_version(db, plugin_id, version)
    if row.lifecycle not in (Lifecycle.draft.value, Lifecycle.validated.value) or (
        row.artifact_sha256 != evidence.get("artifact_sha256")
    ):
        raise IllegalLifecycleMove("changed_during_validation", "the version changed; retry")
    client = client or ClientInfo()
    audit.record(
        db,
        "plugin_validation_finished",
        client,
        actor_user_id=actor_user_id,
        details={
            "plugin": f"{plugin_id}@{version}",
            "passed": evidence["passed"],
            "digest": evidence["digest"],
            "checks": {c["name"]: c["status"] for c in evidence["checks"]},
            "actor": actor[:64],
        },
    )
    if evidence["passed"] and row.lifecycle == Lifecycle.draft.value:
        row = await transition(
            db, plugin_id, version, Lifecycle.validated, actor=actor, reason="validation passed",
            actor_user_id=actor_user_id, client=client, test_evidence=evidence,
        )  # fmt: skip
    elif not evidence["passed"] and row.lifecycle == Lifecycle.validated.value:
        row = await transition(
            db, plugin_id, version, Lifecycle.draft, actor=actor, reason="validation failed",
            actor_user_id=actor_user_id, client=client, test_evidence=evidence,
        )  # fmt: skip
    else:
        row.test_evidence = evidence
        await db.flush()
    return row, evidence


def version_definition(row: PluginVersion) -> dict[str, Any]:
    """The immutable definition an approver approves (no code: the code is the artifact)."""
    schemas = json.dumps(
        [row.input_schema, row.output_schema, row.config_schema], sort_keys=True, default=str
    )
    return {
        "plugin": f"{row.plugin_id}@{row.version}",
        "checksum": row.checksum,
        "closure_checksum": row.closure_checksum,
        "artifact_sha256": row.artifact_sha256,
        "lockfile_sha256": row.lockfile_sha256,
        "sandbox_image": row.sandbox_image,
        "execution_mode": row.execution_mode,
        "trust": row.trust,
        "creation_method": row.creation_method,
        "side_effect": row.side_effect,
        "determinism": row.determinism,
        "idempotent": row.idempotent,
        "retry_eligible": row.retry_eligible,
        "timeout_seconds": row.timeout_seconds,
        "limits": row.limits,
        "permissions": sorted(row.permissions or []),
        "network": row.network,
        "filesystem": row.filesystem,
        "secret_refs": sorted(row.secret_refs or []),  # granted by this approval
        "approval_required": row.approval_required,
        "ai_usage": row.ai_usage,
        "policy": row.policy,
        "dependencies": row.dependencies,
        "schemas_sha256": hashlib.sha256(schemas.encode()).hexdigest(),
    }


async def _approval_artifacts(db: AsyncSession, row: PluginVersion) -> dict[str, Any]:
    content = await artifact_content(db, row.artifact_sha256)
    return {
        "version": version_definition(row),
        "evidence": dict(row.test_evidence or {}),
        "artifact": {
            "declared_sha256": row.artifact_sha256,
            "content_sha256": hashlib.sha256(content).hexdigest() if content else None,
        },
    }


async def request_approval(
    db: AsyncSession,
    gate: Any,  # app.services.approvals.ApprovalGate
    plugin_id: str,
    version: str,
    *,
    requested_by: uuid.UUID,
    client: ClientInfo,
) -> tuple[PluginVersion, Any]:
    """File the ApprovalGate request (kind `plugin.version`) for a validated version and move
    it to `pending_approval`. The approver sees the definition, the evidence and the
    artifact hash; any change before execution invalidates the request (drift)."""
    register_plugin_approvals()
    row = await _locked_version(db, plugin_id, version)
    if row.lifecycle != Lifecycle.validated.value:
        raise IllegalLifecycleMove("not_validated", f"the version is {row.lifecycle}")
    if not is_builtin_row(row) and (
        problems := validation.evidence_problems(row, row.test_evidence)
    ):
        raise IllegalLifecycleMove("validation_required", "; ".join(problems[:5]))
    ref = f"{plugin_id}@{version}"
    req = await gate.request(
        APPROVAL_KIND,
        ref,
        {
            "plugin_id": plugin_id,
            "version": version,
            "checksum": row.checksum,
            "artifact_sha256": row.artifact_sha256,
            "closure_checksum": row.closure_checksum,
            "evidence_digest": (row.test_evidence or {}).get("digest"),
            "trust": row.trust,
            "secret_refs": sorted(row.secret_refs or []),
        },
        None,
        artifacts=await _approval_artifacts(db, row),
        requested_by=requested_by,
        client=client,
        db=db,
        summary=f"Approve plugin {ref} ({row.trust}, {row.execution_mode}, "
        f"side effect {row.side_effect})",
    )
    row.approval_request_id = req.id
    await db.flush()
    row = await transition(
        db, plugin_id, version, Lifecycle.pending_approval, actor=f"user:{requested_by}",
        reason=f"approval requested ({req.id})", actor_user_id=requested_by, client=client,
    )  # fmt: skip
    audit.record(
        db,
        "plugin_approval_requested",
        client,
        actor_user_id=requested_by,
        details={"plugin": ref, "approval_id": str(req.id)},
    )
    return row, req


async def _approval_current_artifacts(ctx: Any, req: Any) -> dict[str, Any]:
    payload = req.payload or {}
    async with ctx.maker() as db:
        row = await get_version(db, payload.get("plugin_id", ""), payload.get("version", ""))
        if row is None:
            return {"version": {"missing": True}, "evidence": {}, "artifact": {}}
        return await _approval_artifacts(db, row)


async def _approval_execute(ctx: Any, req: Any) -> dict[str, Any]:
    """Runs only after the gate's quorum, re-auth and drift check: approve the version."""
    payload = req.payload or {}
    async with ctx.maker() as db:
        await transition(
            db, payload["plugin_id"], payload["version"], Lifecycle.approved,
            actor=f"user:{ctx.actor_user_id}", reason=f"approved ({req.id})",
            actor_user_id=ctx.actor_user_id, client=ctx.client, approval_request_id=req.id,
        )  # fmt: skip
        audit.record(
            db,
            "plugin_approved",
            ctx.client,
            actor_user_id=ctx.actor_user_id,
            details={"plugin": req.target, "approval_id": str(req.id)},
        )
        await db.commit()
    return {"plugin": req.target, "lifecycle": Lifecycle.approved.value}


async def _approval_on_status(db: AsyncSession, req: Any) -> None:
    """A request that ends without approving puts the version back to `validated`."""
    if req.status not in ("denied", "expired", "invalidated", "failed"):
        return
    payload = req.payload or {}
    row = await get_version(db, payload.get("plugin_id", ""), payload.get("version", ""))
    if row is None or row.approval_request_id != req.id:
        return
    if row.lifecycle != Lifecycle.pending_approval.value:
        return
    await transition(
        db, row.plugin_id, row.version, Lifecycle.validated, actor="approval",
        reason=f"approval {req.status}",
    )  # fmt: skip


def register_plugin_approvals() -> None:
    """Register the `plugin.version` approval kind with the existing ApprovalGate registry.
    Idempotent; called on import of app.api.v1.plugins and before filing a request."""
    from app.services.approvals import REGISTRY, ExecutorSpec

    if REGISTRY.get(APPROVAL_KIND) is not None:
        return
    REGISTRY.register(
        ExecutorSpec(
            kind=APPROVAL_KIND,
            execute=_approval_execute,
            current_artifacts=_approval_current_artifacts,
            on_status=_approval_on_status,
        )
    )


async def granted_secrets(db: AsyncSession, row: PluginVersion) -> frozenset[str]:
    """The secret names the version's own executed approval granted (resolve_policy's
    `granted_secrets`). Built-ins and unapproved versions: none."""
    from app.models.approvals import ApprovalRequest

    if is_builtin_row(row) or row.approval_request_id is None or not row.secret_refs:
        return frozenset()
    req = await db.get(ApprovalRequest, row.approval_request_id)
    if req is None or req.kind != APPROVAL_KIND or req.status != "executed":
        return frozenset()
    approved = set((req.payload or {}).get("secret_refs") or [])
    return frozenset(set(row.secret_refs) & approved)


# --- revocation -------------------------------------------------------------------------------

RunningAction = Literal["none", "finish_flagged", "cancel_at_heartbeat"]


@dataclass(frozen=True, slots=True)
class RevocationStatus:
    """What the engine does about a version (workstream B calls `revocation_status`).

    * new executions: refused (`plugin_revoked`, resolve_policy);
    * running executions: `running_action(isolation)` -
      - `cancel_at_heartbeat`: category `security` and a sandbox execution: the engine
        cancels it at its next heartbeat (Hooks.cancelled kills the container);
      - `finish_flagged`: everything else (in-process work cannot be killed safely): the
        step finishes, its execution gets `policy_violations += ["plugin_revoked"]`;
    * dependents of a step whose plugin was revoked before it finished are refused
      (`skip_reason='upstream_revoked'`), whatever the category.
    """

    ref: str
    revoked: bool
    category: str | None = None
    reason: str | None = None
    at: datetime | None = None

    def running_action(self, isolation: str | None) -> RunningAction:
        if not self.revoked:
            return "none"
        if self.category == "security" and isolation in (
            Isolation.runc_hardened.value,
            Isolation.runsc.value,
        ):
            return "cancel_at_heartbeat"
        return "finish_flagged"

    @property
    def dependents_refused(self) -> bool:
        return self.revoked


def _split_reason(reason: str | None) -> tuple[str | None, str | None]:
    if not reason:
        return None, None
    cat, sep, rest = reason.partition(": ")
    if sep and cat in REVOKE_CATEGORIES:
        return cat, rest
    return "other", reason


async def revocation_status(db: AsyncSession, refs: Iterable[str]) -> dict[str, RevocationStatus]:
    pairs = [parse_ref(r) for r in sorted(set(refs))]
    out = {f"{p}@{v}": RevocationStatus(f"{p}@{v}", False) for p, v in pairs}
    if not pairs:
        return out
    rows = (
        await db.execute(
            select(
                PluginVersion.plugin_id,
                PluginVersion.version,
                PluginVersion.lifecycle,
                PluginVersion.lifecycle_reason,
                PluginVersion.lifecycle_changed_at,
            ).where(sa.tuple_(PluginVersion.plugin_id, PluginVersion.version).in_(pairs))
        )
    ).all()
    for pid, ver, lc, reason, at in rows:
        if lc == Lifecycle.revoked.value:
            cat, why = _split_reason(reason)
            out[f"{pid}@{ver}"] = RevocationStatus(f"{pid}@{ver}", True, cat, why, at)
    return out


async def revoke(
    db: AsyncSession,
    plugin_id: str,
    version: str,
    *,
    reason: str,
    category: RevokeCategory = "other",
    actor: str,
    actor_user_id: uuid.UUID | None = None,
    client: ClientInfo | None = None,
) -> tuple[PluginVersion, list[uuid.UUID]]:
    """Revoke (terminal). Returns the running executions of the version; each run with one
    gets a `plugin_revoked` trace event carrying the action the engine takes."""
    from app.models.orch import OrchEvent

    if category not in REVOKE_CATEGORIES:
        raise RegistryError("bad_category", f"category is one of {', '.join(REVOKE_CATEGORIES)}")
    text = f"{category}: {reason.strip()}"[:300]
    row = await transition(
        db, plugin_id, version, Lifecycle.revoked, actor=actor, reason=text,
        actor_user_id=actor_user_id, client=client,
    )  # fmt: skip
    status = RevocationStatus(f"{plugin_id}@{version}", True, category, reason)
    running = (
        await db.execute(
            select(
                PluginExecution.id,
                PluginExecution.run_id,
                PluginExecution.step_id,
                PluginExecution.correlation_id,
                PluginExecution.isolation,
            ).where(
                PluginExecution.plugin_id == plugin_id,
                PluginExecution.plugin_version == version,
                PluginExecution.status == "running",
            )
        )
    ).all()
    for ex_id, run_id, step_id, corr, isolation in running:
        if run_id is None:
            continue
        db.add(
            OrchEvent(
                task_id=run_id,
                step_id=step_id,
                event="plugin_revoked",
                actor="registry",
                detail={
                    "plugin": f"{plugin_id}@{version}",
                    "category": category,
                    "action": status.running_action(isolation),
                    "execution_id": str(ex_id),
                },
                correlation_id=corr,
                execution_id=ex_id,
                plugin_id=plugin_id,
                plugin_version=version,
            )
        )
    audit.record(
        db,
        "plugin_revoked",
        client or ClientInfo(),
        actor_user_id=actor_user_id,
        details={
            "plugin": f"{plugin_id}@{version}",
            "category": category,
            "running_executions": len(running),
            "actor": actor[:64],
        },
    )
    await db.flush()
    return row, [r[0] for r in running]


# --- import -----------------------------------------------------------------------------------


async def import_bundle(
    db: AsyncSession,
    b: validation.Bundle,
    *,
    actor: str,
    actor_user_id: uuid.UUID | None = None,
    client: ClientInfo | None = None,
    sandbox_image: str | None = None,
    now: datetime | None = None,
) -> tuple[PluginVersion, bool]:
    """Store a sandbox bundle (plugins.artifacts) and its `draft` version (creation_method
    imported/ai_generated, trust reviewed/untrusted, execution_mode sandbox). Nothing is
    imported or executed. Re-importing the identical bundle returns the existing version
    (created=False); a different bundle under an existing id@version is a conflict."""
    now = now or datetime.now(UTC)
    client = client or ClientInfo()
    m = b.manifest
    if m.describe_only:
        raise RegistryError("describe_only", "imports carry code")
    if problems := m.problems():
        raise RegistryError("invalid_manifest", "; ".join(problems[:5]))
    values = validation.version_values_from_manifest(b, sandbox_image=sandbox_image)
    existing = await get_version(db, m.plugin_id, m.version)
    if existing is not None:
        if existing.artifact_sha256 == values["artifact_sha256"]:
            return existing, False
        raise VersionConflict([m.ref], SyncReport(conflicts=[m.ref]))
    plugin = await db.get(Plugin, m.plugin_id)
    if plugin is not None and plugin.creation_method == CreationMethod.builtin.value:
        raise RegistryError("builtin_plugin_id", "an import cannot add versions to a built-in")
    sha = await _record_artifact(db, b, actor=actor)
    await db.execute(
        pg_insert(Plugin)
        .values(
            id=m.plugin_id,
            name=m.name,
            description=m.description,
            category=m.category.value,
            capabilities=list(m.capabilities),
            tags=["imported"],
            author=m.author[:120],
            creation_method=m.creation_method,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    inserted = (
        await db.execute(
            pg_insert(PluginVersion)
            .values(
                **values,
                created_at=now,
                lifecycle=Lifecycle.draft.value,
                lifecycle_changed_at=now,
                lifecycle_changed_by=actor[:64],
                lifecycle_reason="imported for review",
                test_evidence={},
            )
            .on_conflict_do_nothing(constraint="uq_plugin_versions_plugin_version")
            .returning(PluginVersion.id)
        )
    ).first()
    if inserted is None:  # a concurrent import of the same id@version
        raise VersionConflict([m.ref], SyncReport(conflicts=[m.ref]))
    audit.record(
        db,
        "plugin_imported",
        client,
        actor_user_id=actor_user_id,
        details={
            "plugin": m.ref,
            "artifact_sha256": sha,
            "trust": m.trust,
            "creation_method": m.creation_method,
            "files": len(b.files),
            "actor": actor[:64],
        },
    )
    audit.record(
        db,
        "plugin_lifecycle_draft",
        client,
        actor_user_id=actor_user_id,
        details={"plugin": m.ref, "from": None, "to": "draft", "reason": "import",
                 "actor": actor[:64]},
    )  # fmt: skip
    row = await get_version(db, m.plugin_id, m.version)
    assert row is not None
    return row, True


# --- eligibility ------------------------------------------------------------------------------

_COMPAT_DEFAULTS: dict[str, Any] = {
    "plugin_id": "unknown.plugin",
    "version": "0.0.0",
    "side_effect": "none",
    "network": "none",
    "filesystem": "none",
    "secret_refs": [],
    "timeout_seconds": 30,
    "limits": {},
    "policy": {},
    "determinism": "deterministic",
    "ai_usage": "none",
    "idempotent": True,
    "retry_eligible": False,
    "artifact_sha256": None,
    "closure_checksum": None,
    "approval_request_id": None,
}


class _CompatRow:
    """A version view with the Phase 3 columns defaulted, for Phase 2 callers that pass a
    partial row (test doubles). Real rows have every column, so nothing is defaulted."""

    def __init__(self, row: Any) -> None:
        self._row = row

    def __getattr__(self, name: str) -> Any:
        try:
            return getattr(self._row, name)
        except AttributeError:
            if name in _COMPAT_DEFAULTS:
                return _COMPAT_DEFAULTS[name]
            raise


_SANDBOX_FAMILY = frozenset(
    {
        "sandbox_required",
        "isolation_unavailable",
        "isolation_insufficient",
        "artifact_missing",
        "integrity_mismatch",
    }
)


def check_eligible(
    row: PluginVersion | Any,
    permission: PermissionContext,
    *,
    approved: bool = False,
    settings: PolicySettings | None = None,
    python_only: bool = False,
    stop_target_in_scope: bool | None = None,
) -> list[str]:
    """Reasons this version may not execute *in-process* for `permission` now ([] =
    eligible). A thin wrapper over `resolve_policy` (the single eligibility decision) that
    keeps the Phase 2 codes and order: `lifecycle_<state>`, `execution_mode_unavailable`,
    `permission_denied`, `approval_required`, `untrusted`, `trust_not_builtin`,
    `creation_method_not_builtin`, then any Phase 3 refusal (`integrity_mismatch`,
    `secret_not_granted`, `network_unavailable`, `filesystem_denied`,
    `python_only_ai_plugin`, `policy_unknown_value`...).

    `stop_target_in_scope`: `authorize_stop_target()` for the concrete target of a `stop`
    version (the executor checks it itself before calling); None refuses a stop as before.

    In-process execution is for built-in code only: a sandbox-bound version is refused here
    by its Phase 2 codes (it runs through the sandbox path, which calls resolve_policy with
    the launcher's isolation)."""
    view = _CompatRow(row)
    cfg = settings or DefaultPolicySettings()
    integrity = builtin_integrity(view)
    d = resolve_policy(
        view,
        permission,
        settings=cfg,
        approved=approved,
        python_only=python_only,
        integrity_ok=integrity,
        stop_target_in_scope=stop_target_in_scope,
    )
    try:
        in_process = required_isolation(view, cfg) is Isolation.inproc
    except (ValueError, AttributeError):
        in_process = False
    lifecycle: list[str] = []
    rest: list[str] = []
    for code in d.refusals:
        if code == "plugin_revoked":
            lifecycle.append("lifecycle_revoked")
        elif code.startswith("lifecycle_"):
            lifecycle.append(code)
        elif code == "execution_mode_unavailable" or (not in_process and code in _SANDBOX_FAMILY):
            continue  # the mode and trust codes below say it the Phase 2 way
        elif code == "approval_required" and not view.approval_required:
            continue  # the version-approval rule: the trust codes below refuse it anyway
        else:
            rest.append(code)
    out = list(lifecycle)
    if view.execution_mode != ExecutionMode.inproc.value:
        out.append("execution_mode_unavailable")
    for code in ("permission_denied", "approval_required"):
        if code in rest:
            out.append(code)
            rest.remove(code)
    if view.trust == Trust.untrusted.value:
        out.append("untrusted")
    elif view.trust != Trust.builtin.value:
        out.append("trust_not_builtin")
    if view.creation_method != CreationMethod.builtin.value:
        out.append("creation_method_not_builtin")
    return out + rest


# --- stop scoping (P2-D5) ---------------------------------------------------------------------

SUBMIT_ACTION = "freefall.task.submit"
SUBMIT_PLUGIN = "orch.freefall.task.submit"
# The input field naming the concrete target of a `stop` version (the Freefall task id of
# `orch.freefall.task.cancel@1.1.0`).
STOP_TARGET_INPUT = "task_id"


@dataclass(frozen=True, slots=True)
class StopScope:
    allowed: bool
    reason: Literal["submitted_by_run", "submitted_by_owner", "out_of_scope", "invalid_target"]


async def authorize_stop_target(
    db: AsyncSession,
    *,
    owner_user_id: uuid.UUID | None,
    target_task_id: str,
    run_id: uuid.UUID | None = None,
) -> StopScope:
    """May `owner_user_id` stop Freefall task `target_task_id` (resolve_policy's
    `stop_target_in_scope`)?

    * Inside a workflow run (`run_id`): only a task that run itself submitted and recorded:
      a succeeded `freefall.task.submit` step of the run whose output names the task, or a
      committed / reconciled-done ledger entry (orch.side_effects) of the run's submit.
    * Outside a run: a task the same owner submitted, through any of their orch tasks (the
      same records) or the admin Freefall API (`freefall_task_submitted` audit event).

    Anything else is out of scope. Read-only; the caller writes nothing on refusal."""
    from app.models.auth import AuditEvent
    from app.models.orch import OrchSideEffect, OrchStep, OrchTask

    target = (target_task_id or "").strip()
    if owner_user_id is None or not target or len(target) > 128:
        return StopScope(False, "invalid_target")
    step_q = (
        select(OrchStep.task_id)
        .join(OrchTask, OrchTask.id == OrchStep.task_id)
        .where(
            OrchTask.owner_user_id == owner_user_id,
            OrchStep.status == "succeeded",
            sa.or_(OrchStep.action == SUBMIT_ACTION, OrchStep.plugin_id == SUBMIT_PLUGIN),
            sa.or_(
                OrchStep.output["task_id"].astext == target,
                OrchStep.output["result"]["task_id"].astext == target,
            ),
        )
    )
    ledger_q = (
        select(OrchSideEffect.task_id)
        .join(OrchTask, OrchTask.id == OrchSideEffect.task_id)
        .where(
            OrchTask.owner_user_id == owner_user_id,
            sa.or_(
                OrchSideEffect.plugin_id == SUBMIT_PLUGIN,
                OrchSideEffect.kind == "freefall_submit",
            ),
            OrchSideEffect.status.in_(("committed", "reconciled_done")),
            sa.or_(
                OrchSideEffect.result["task_id"].astext == target,
                OrchSideEffect.target == target,
            ),
        )
    )
    if run_id is not None:
        step_q = step_q.where(OrchStep.task_id == run_id)
        ledger_q = ledger_q.where(OrchSideEffect.task_id == run_id)
    if await db.scalar(step_q.limit(1)) is not None or (
        await db.scalar(ledger_q.limit(1)) is not None
    ):
        return StopScope(True, "submitted_by_run" if run_id is not None else "submitted_by_owner")
    if run_id is None:
        audited = await db.scalar(
            select(AuditEvent.id)
            .where(
                AuditEvent.event_type == "freefall_task_submitted",
                AuditEvent.actor_user_id == owner_user_id,
                AuditEvent.details["task_id"].astext == target,
            )
            .limit(1)
        )
        if audited is not None:
            return StopScope(True, "submitted_by_owner")
    return StopScope(False, "out_of_scope")


async def stop_scope(
    db: AsyncSession,
    row: Any,
    *,
    inputs: Mapping[str, Any],
    input_refs: Mapping[str, str],
    correlation_id: uuid.UUID,
    owner_user_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
) -> StopScope | None:
    """`authorize_stop_target` for the concrete target of a `side_effect=stop` version: its
    `task_id` input, a literal or an `exec:` ref resolved for this owner and correlation (the
    executor's own ref rules). None for any other version; a target that does not resolve to
    a string is `invalid_target`. Read-only."""
    if getattr(row, "side_effect", None) != SideEffect.stop.value:
        return None
    target: Any = inputs.get(STOP_TARGET_INPUT)
    ref = input_refs.get(STOP_TARGET_INPUT)
    if target is None and ref:
        from app.plugins.executor import resolve_refs  # local: executor imports this module

        try:
            got = await resolve_refs(
                db, {STOP_TARGET_INPUT: ref}, correlation_id=correlation_id,
                user_id=owner_user_id,
            )  # fmt: skip
        except Exception:  # unresolvable: the target is unknown
            got = {}
        target = got.get(STOP_TARGET_INPUT)
    if not isinstance(target, str):
        return StopScope(False, "invalid_target")
    return await authorize_stop_target(
        db, owner_user_id=owner_user_id, target_task_id=target, run_id=run_id
    )


# --- idempotent lifecycle requests (migration 0047) -------------------------------------------

_META = sa.MetaData()
lifecycle_requests = sa.Table(
    "lifecycle_requests",
    _META,
    sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
    sa.Column("actor_user_id", sa.Uuid, nullable=False),
    sa.Column("idempotency_key", sa.String(128), nullable=False),
    sa.Column("operation", sa.String(32), nullable=False),
    sa.Column("plugin_id", sa.String(100), nullable=False),
    sa.Column("version", sa.String(32), nullable=False),
    sa.Column("request_digest", sa.String(64), nullable=False),
    sa.Column("result", JSONB, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    schema="plugins",
)


@dataclass(frozen=True, slots=True)
class Replay:
    operation: str
    plugin_id: str
    version: str
    result: Mapping[str, Any]


class IdempotencyConflict(RegistryError):
    status = 409


def request_digest(operation: str, plugin_id: str, version: str, body: Mapping[str, Any]) -> str:
    doc = {"op": operation, "plugin": f"{plugin_id}@{version}", "body": dict(body)}
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


async def find_replay(
    db: AsyncSession, *, actor_user_id: uuid.UUID, key: str, digest: str
) -> Replay | None:
    """A finished request with this key: the same request replays (None = new); a
    different request with the same key is a 409."""
    t = lifecycle_requests
    row = (
        await db.execute(
            select(t.c.operation, t.c.plugin_id, t.c.version, t.c.request_digest, t.c.result).where(
                t.c.actor_user_id == actor_user_id, t.c.idempotency_key == key
            )
        )
    ).first()
    if row is None:
        return None
    if row.request_digest != digest:
        raise IdempotencyConflict(
            "idempotency_conflict", "this Idempotency-Key was used for another request"
        )
    return Replay(row.operation, row.plugin_id, row.version, row.result)


async def remember_request(
    db: AsyncSession,
    *,
    actor_user_id: uuid.UUID,
    key: str,
    digest: str,
    operation: str,
    plugin_id: str,
    version: str,
    result: Mapping[str, Any],
) -> None:
    """Record a finished request in the caller's transaction (a racing duplicate fails on
    the unique key and rolls back with nothing applied)."""
    await db.execute(
        sa.insert(lifecycle_requests).values(
            actor_user_id=actor_user_id,
            idempotency_key=key,
            operation=operation,
            plugin_id=plugin_id,
            version=version,
            request_digest=digest,
            result=dict(result),
            created_at=datetime.now(UTC),
        )
    )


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
