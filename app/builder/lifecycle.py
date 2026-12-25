"""Approval and lifecycle of builder output (Phase 4, Workstream E).

Workflow proposals
------------------
A `valid` workflow proposal is published only through the existing ApprovalGate
(app/services/approvals.py), kind `builder.workflow`:

    req = await submit_workflow(db, gate, proposal, requested_by=user, client=..., settings=...)
    # an admin: POST /api/v1/approvals/{req.id}/approve (password or re-auth stamp)

The request binds four named artifacts, computed from the (immutable) proposal row and the
registry as it is now (a dry-run `compile_v2` of the definition under its publish id):

    definition    the canonical v2 definition exactly as it will be published
    plan          {definition_sha256, plan_sha256, pins: {ref: {checksum, closure_checksum,
                  artifact_sha256?}}}
    permissions   sorted union of the pinned versions' permissions (JSON list text)
    side_effects  {step key: side effect}

`current_artifacts` recomputes them when the quorum is reached. A changed pin checksum, a
disabled or revoked plugin, a definition that no longer compiles, or a proposal that is no
longer `submitted` under this request (superseded, rejected...) gives different artifacts, and
the gate marks the request `invalidated` without running the executor. The executor re-checks
everything inside its own transaction (request status, hash chain, approvers, artifacts),
then publishes with `workflows.create_version` (immutable `orch.workflow_versions` row),
records the requirement mapping and marks the proposal `published`. It is idempotent.

Generated plugins
-----------------
`plugin_stage` derives the logical stage of a plugin proposal; `register_plugin_draft` (admins
only) imports a statically validated package as a registry `draft` through
`registry.import_bundle`. Nothing here imports or executes generated code. A draft can only
reach `validated` with sandbox evidence (`registry.validate`), so without approved isolation
it stays `sandbox_validation_pending` and can never be approved or activated.
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.builder.contracts import PluginStage, ProposalOrigin, ProposalStatus, StaticReport
from app.builder.settings import BuilderSettings, builder_settings
from app.core.config import Settings
from app.core.logging import get_logger
from app.models.approvals import ApprovalArtifact, ApprovalEvent, ApprovalRequest
from app.models.auth import ROLE_ADMIN, Role, User
from app.models.builder import (
    BuilderPluginProposal,
    BuilderRequirement,
    BuilderRequirementMapping,
    BuilderWorkflowProposal,
)
from app.models.orch import OrchWorkflowVersion
from app.models.plugins import PluginVersion
from app.plugins import registry, validation, workflows
from app.plugins.contract import Lifecycle
from app.plugins.redact import digest
from app.services import audit
from app.services.approvals import (
    REGISTRY,
    ApprovalGate,
    ExecContext,
    ExecutorSpec,
    artifact_sha256,
    assert_kind_allowed,
    combined_sha256,
    load_policy,
    verify_chain,
)
from app.services.audit import ClientInfo
from app.workflows.definition import WorkflowDefinitionV2
from app.workflows.definition import canonical_definition as canonical_v2

log = get_logger("builder.lifecycle")

KIND_WORKFLOW = "builder.workflow"
ARTIFACT_NAMES = ("definition", "permissions", "plan", "side_effects")
WORKFLOW_ID_RE = re.compile(workflows.WORKFLOW_ID_RE)
WORKFLOW_ID_MAX = 100
SUBMITTABLE = frozenset({ProposalStatus.valid.value})


class LifecycleError(Exception):
    """A lifecycle call that cannot proceed. `status` is the HTTP status to answer."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code


# --- workflow id ------------------------------------------------------------------------------


def slugify(text: str, *, max_len: int) -> str:
    """Lower-case `[a-z][a-z0-9_]*` from free text (at most `max_len` characters)."""
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    slug = re.sub(r"^[0-9_]+", "", slug)
    slug = slug[:max_len].rstrip("_") or "workflow"
    return slug


def publish_workflow_id(namespace: str, proposal_id: uuid.UUID) -> str:
    """`<namespace>.wf_<12 hex of the proposal id>`: neutral, so the shared workflow catalogue
    never carries the requester's text in an id. Valid for WORKFLOW_ID_RE."""
    wid = f"{namespace}.wf_{proposal_id.hex[:12]}"
    if len(wid) > WORKFLOW_ID_MAX or not WORKFLOW_ID_RE.match(wid):  # pragma: no cover
        raise LifecycleError(500, "workflow_id_invalid", "could not derive a workflow id")
    return wid


# --- artifacts --------------------------------------------------------------------------------


class _NotPublishable(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _publish_definition(
    db: AsyncSession, proposal: BuilderWorkflowProposal, workflow_id: str, settings: Settings
) -> tuple[WorkflowDefinitionV2, dict[str, Any]]:
    """(definition under its publish id, the four bound artifacts). Raises _NotPublishable."""
    raw = proposal.definition
    if not isinstance(raw, Mapping) or raw.get("schema_version") != 2:
        raise _NotPublishable("not_v2", "builder workflows are schema_version 2 definitions")
    try:
        defn = WorkflowDefinitionV2.model_validate({**raw, "id": workflow_id})
    except ValidationError as exc:
        raise _NotPublishable("invalid_definition", f"{exc.error_count()} problem(s)") from None
    try:
        compiled = await workflows.compile_v2(db, defn, settings=settings)
    except workflows.WorkflowError as exc:
        raise _NotPublishable(exc.code, exc.message) from None
    pins: dict[str, Any] = dict(compiled.plan.get("plugins") or {})
    permissions: set[str] = set()
    for ref in pins:
        plugin_id, version = registry.parse_ref(ref)
        row = await registry.get_version(db, plugin_id, version)
        if row is None:  # compile_v2 refused it already; belt and braces
            raise _NotPublishable("unknown_plugin_version", f"{ref} is not registered")
        permissions.update(row.permissions or ())
    artifacts = {
        "definition": canonical_v2(defn),
        "plan": {
            "definition_sha256": compiled.definition_sha256,
            "plan_sha256": compiled.plan_sha256,
            "pins": pins,
        },
        # The gate hashes Mappings, str and bytes only (a list would be passed to bytes()):
        # the sorted list travels as its canonical JSON text.
        "permissions": json.dumps(sorted(permissions), separators=(",", ":")),
        "side_effects": {s["key"]: s["side_effect"] for s in compiled.plan.get("steps") or []},
    }
    return defn, artifacts


def _refused(code: str, message: str) -> dict[str, Any]:
    """What `current_artifacts` returns when the request may no longer execute: a different
    artifact set, so the gate's drift check invalidates the request."""
    return {"refused": {"code": code, "message": message[:300]}}


async def _artifacts_now(
    db: AsyncSession, req: ApprovalRequest, settings: Settings
) -> tuple[BuilderWorkflowProposal | None, dict[str, Any]]:
    payload = req.payload or {}
    try:
        proposal_id = uuid.UUID(str(payload.get("proposal_id")))
    except ValueError:
        return None, _refused("bad_payload", "no proposal id")
    proposal = await db.get(BuilderWorkflowProposal, proposal_id)
    if proposal is None:
        return None, _refused("proposal_missing", "the proposal no longer exists")
    if proposal.approval_request_id != req.id:
        return proposal, _refused("other_request", "the proposal is bound to another request")
    if proposal.status != ProposalStatus.submitted.value:
        return proposal, _refused("proposal_" + proposal.status, f"proposal is {proposal.status}")
    if str(proposal.owner_user_id) != str(payload.get("owner_user_id")):
        return proposal, _refused("owner_changed", "the proposal owner differs")
    wid = str(payload.get("workflow_id_to_publish") or "")
    if not WORKFLOW_ID_RE.match(wid) or len(wid) > WORKFLOW_ID_MAX:
        return proposal, _refused("bad_workflow_id", "invalid workflow id")
    try:
        _, artifacts = await _publish_definition(db, proposal, wid, settings)
    except _NotPublishable as exc:
        return proposal, _refused(exc.code, exc.message)
    return proposal, artifacts


async def _current_artifacts(ctx: ExecContext, req: ApprovalRequest) -> dict[str, Any]:
    async with ctx.maker() as db:
        _, artifacts = await _artifacts_now(db, req, ctx.settings)
        return artifacts


def _shas(artifacts: Mapping[str, Any]) -> dict[str, str]:
    """The per-name sha256 the gate stores (artifact_sha256 = sha256 of canonical JSON)."""
    return {k: str(artifact_sha256(v)) for k, v in artifacts.items()}


# --- the request check the executor repeats ----------------------------------------------------


async def _admin_ids(db: AsyncSession, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    rows = (
        await db.scalars(
            select(User.id)
            .join(Role, User.role_id == Role.id)
            .where(User.id.in_(ids), Role.name == ROLE_ADMIN, User.is_active.is_(True))
        )
    ).all()
    return set(rows)


async def request_problems(
    db: AsyncSession, req_id: uuid.UUID, *, allowed_status: tuple[str, ...] = ("approved",)
) -> list[str]:
    """Why the stored request does not prove a real gate approval ([] = it does): status, an
    intact event hash chain ending in `approved`, enough distinct active admin approvers (none
    of them the requester under a no-self-approval policy, checked against the policy as
    configured now, not only the request's snapshot), and the stored artifact rows matching
    the request's combined sha256. Rows written past the gate (a forged status, artifact or
    event) fail here."""
    req = await db.get(ApprovalRequest, req_id, populate_existing=True)
    if req is None:
        return ["no such approval request"]
    problems: list[str] = []
    if req.kind != KIND_WORKFLOW:
        problems.append("the approval is for another operation")
    if req.status not in allowed_status:
        problems.append(f"the approval is {req.status}")
    events = list(
        (
            await db.scalars(
                select(ApprovalEvent)
                .where(ApprovalEvent.request_id == req.id)
                .order_by(ApprovalEvent.id)
            )
        ).all()
    )
    chain = verify_chain(events, req.event_head_hash)
    if chain.status != "ok":
        problems.append(f"approval event chain {chain.status} ({chain.reason or 'no events'})")
    names = [e.event for e in events]
    if not names or names[0] != "requested":
        problems.append("the request was not filed through the gate")
    if "approved" not in names:
        problems.append("no approval was recorded through the gate")
    elif any(n in ("denied", "expired", "invalidated", "failed") for n in names):
        problems.append("the request ended without approving")
    approvers: list[uuid.UUID] = []
    for e in events:
        if e.event in ("approval_recorded", "approved") and e.actor and e.actor not in approvers:
            approvers.append(e.actor)
    admins = await _admin_ids(db, approvers)
    policy = await load_policy(db, req.policy_subject or req.kind)
    need = max(req.required_approvals, policy.required_approvals, 1)
    counted = [a for a in approvers if a in admins]
    if not policy.allow_self_approval or not (req.policy or {}).get("allow_self_approval", True):
        counted = [a for a in counted if a != req.requested_by]
    if len(counted) < need:
        problems.append(f"{len(counted)} valid admin approval(s), {need} required")
    stored = {
        name: sha
        for name, sha in (
            await db.execute(
                select(ApprovalArtifact.name, ApprovalArtifact.sha256).where(
                    ApprovalArtifact.request_id == req.id
                )
            )
        ).all()
    }
    if sorted(stored) != list(ARTIFACT_NAMES):
        problems.append("the bound artifact set is not the builder.workflow set")
    if combined_sha256(stored) != req.artifact_sha256:
        problems.append("stored artifacts differ from the request's artifact sha256")
    requested = next((e for e in events if e.event == "requested"), None)
    if requested is not None and (requested.details or {}).get("artifact_sha256") != (
        req.artifact_sha256
    ):
        problems.append("the artifact sha256 changed after the request was filed")
    return problems


# --- executor ---------------------------------------------------------------------------------


def _published_result(proposal: BuilderWorkflowProposal, created: bool) -> dict[str, Any]:
    return {
        "proposal_id": str(proposal.id),
        "workflow_id": proposal.published_workflow_id,
        "version": proposal.published_version,
        "created": created,
    }


async def _execute(ctx: ExecContext, req: ApprovalRequest) -> dict[str, Any]:
    """Runs after the gate's quorum, re-auth and drift check (and may be retried): re-verify
    everything in one transaction, then publish."""
    payload = req.payload or {}
    proposal_id = uuid.UUID(str(payload["proposal_id"]))
    async with ctx.maker() as db, db.begin():
        proposal = await db.scalar(
            select(BuilderWorkflowProposal)
            .where(BuilderWorkflowProposal.id == proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if proposal is None:
            raise LifecycleError(409, "proposal_missing", "the proposal no longer exists")
        if proposal.approval_request_id != req.id:
            raise LifecycleError(409, "other_request", "the proposal is bound to another request")
        if proposal.status == ProposalStatus.published.value:  # a retried executor
            problems = await request_problems(db, req.id, allowed_status=("approved", "executed"))
            if problems:
                raise LifecycleError(409, "approval_not_verified", "; ".join(problems[:5]))
            return _published_result(proposal, False)
        if proposal.status != ProposalStatus.submitted.value:
            raise LifecycleError(409, "proposal_not_submitted", f"proposal is {proposal.status}")
        problems = await request_problems(db, req.id)
        if problems:
            raise LifecycleError(409, "approval_not_verified", "; ".join(problems[:5]))
        stored_req = await db.get(ApprovalRequest, req.id)
        assert stored_req is not None
        wid = str(payload.get("workflow_id_to_publish") or "")
        _, artifacts = await _artifacts_now(db, stored_req, ctx.settings)
        stored = {
            name: sha
            for name, sha in (
                await db.execute(
                    select(ApprovalArtifact.name, ApprovalArtifact.sha256).where(
                        ApprovalArtifact.request_id == req.id
                    )
                )
            ).all()
        }
        if _shas(artifacts) != stored:
            raise LifecycleError(409, "artifact_drift", "the bound content or pins changed")
        defn = WorkflowDefinitionV2.model_validate(artifacts["definition"])
        existing = (
            await db.scalars(
                select(OrchWorkflowVersion.sha256).where(OrchWorkflowVersion.workflow_id == wid)
            )
        ).all()
        want = artifacts["plan"]["definition_sha256"]
        if any(sha != want for sha in existing):
            raise LifecycleError(409, "workflow_id_taken", f"{wid} holds another definition")
        row, created = await workflows.create_version(
            db, defn, actor=f"approval:{req.id}", settings=ctx.settings
        )
        if row.sha256 != want or row.plan_sha256 != artifacts["plan"]["plan_sha256"]:
            raise LifecycleError(409, "artifact_drift", "the published plan differs")
        requirement = await db.get(BuilderRequirement, proposal.requirement_id)
        assert requirement is not None
        await db.execute(
            pg_insert(BuilderRequirementMapping)
            .values(
                requirement_key=requirement.requirement_key,
                workflow_id=row.workflow_id,
                workflow_version=row.version,
                source_proposal_id=proposal.id,
            )
            .on_conflict_do_nothing(constraint="uq_requirement_mappings")
        )
        proposal.status = ProposalStatus.published.value
        proposal.published_workflow_id = row.workflow_id
        proposal.published_version = row.version
        proposal.note = f"published by approval {req.id}"
        await db.flush()
        audit.record(
            db,
            "builder_workflow_published",
            ctx.client,
            actor_user_id=ctx.actor_user_id,
            details={
                "approval_id": str(req.id),
                "proposal_id": str(proposal.id),
                "workflow": f"{row.workflow_id}@{row.version}",
                "plan_sha256": row.plan_sha256,
                "created": created,
            },
        )
        log.info(
            "builder_workflow_published",
            approval_id=str(req.id),
            workflow=row.workflow_id,
            version=row.version,
        )
        return _published_result(proposal, created)


async def _on_status(db: AsyncSession, req: ApprovalRequest) -> None:
    """denied/expired -> rejected; invalidated/failed -> invalidated. Only a proposal still
    `submitted` under this very request changes (a superseded one stays superseded)."""
    mapping = {
        "denied": ProposalStatus.rejected,
        "expired": ProposalStatus.rejected,
        "invalidated": ProposalStatus.invalidated,
        "failed": ProposalStatus.invalidated,
    }
    to = mapping.get(req.status)
    if to is None:
        return
    try:
        proposal_id = uuid.UUID(str((req.payload or {}).get("proposal_id")))
    except ValueError:
        return
    proposal = await db.get(BuilderWorkflowProposal, proposal_id, with_for_update=True)
    if proposal is None or proposal.approval_request_id != req.id:
        return
    if proposal.status != ProposalStatus.submitted.value:
        return
    proposal.status = to.value
    reason = (req.result or {}).get("reason") or (req.result or {}).get("code")
    proposal.note = f"approval {req.status}" + (f": {reason}" if reason else "")
    await db.flush()


def register_builder_approvals() -> None:
    """Register `builder.workflow` with the existing ApprovalGate registry (idempotent)."""
    if REGISTRY.get(KIND_WORKFLOW) is not None:
        return
    assert_kind_allowed(KIND_WORKFLOW)
    REGISTRY.register(
        ExecutorSpec(
            kind=KIND_WORKFLOW,
            execute=_execute,
            current_artifacts=_current_artifacts,
            on_status=_on_status,
        )
    )


# --- submit -----------------------------------------------------------------------------------


async def submit_workflow(
    db: AsyncSession,
    gate: ApprovalGate,
    proposal: BuilderWorkflowProposal,
    *,
    requested_by: User,
    client: ClientInfo,
    settings: Settings,
    builder: BuilderSettings | None = None,
) -> ApprovalRequest:
    """File the `builder.workflow` request for a `valid` proposal of the caller (the owner),
    in the caller's transaction (the caller commits). Older submitted revisions of the same
    requirement become `superseded`; their pending requests can no longer execute (their
    artifacts no longer match: the gate invalidates them on approval)."""
    register_builder_approvals()
    builder = builder or builder_settings()
    locked = await db.scalar(
        select(BuilderWorkflowProposal)
        .where(BuilderWorkflowProposal.id == proposal.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None or locked.owner_user_id != requested_by.id:
        raise LifecycleError(404, "not_found", "no such proposal")
    proposal = locked
    if proposal.status not in SUBMITTABLE:
        raise LifecycleError(
            409, "proposal_not_submittable", f"a {proposal.status} proposal cannot be submitted"
        )
    if proposal.origin == ProposalOrigin.reuse.value:
        raise LifecycleError(
            409, "reuse_needs_no_approval", "a reused workflow version is already approved"
        )
    try:
        stored = WorkflowDefinitionV2.model_validate(proposal.definition)
    except ValidationError:
        raise LifecycleError(409, "proposal_not_submittable", "invalid definition") from None
    if digest(canonical_v2(stored)) != proposal.definition_sha256:
        raise LifecycleError(409, "proposal_integrity", "definition sha256 mismatch")
    if (proposal.compile or {}).get("blocked_steps"):
        raise LifecycleError(409, "proposal_blocked", "steps need a capability that is not active")
    requirement = await db.get(BuilderRequirement, proposal.requirement_id)
    if requirement is None or requirement.owner_user_id != proposal.owner_user_id:
        raise LifecycleError(404, "not_found", "no such requirement")
    newer = await db.scalar(
        select(BuilderWorkflowProposal.id).where(
            BuilderWorkflowProposal.requirement_id == proposal.requirement_id,
            BuilderWorkflowProposal.status == ProposalStatus.submitted.value,
            BuilderWorkflowProposal.revision > proposal.revision,
        )
    )
    if newer is not None:
        raise LifecycleError(409, "newer_revision_pending", "a later revision is awaiting approval")
    wid = publish_workflow_id(builder.BUILDER_WORKFLOW_NAMESPACE, proposal.id)
    try:
        defn, artifacts = await _publish_definition(db, proposal, wid, settings)
    except _NotPublishable as exc:
        raise LifecycleError(409, "proposal_not_compilable", f"{exc.code}: {exc.message}") from None

    older = (
        await db.scalars(
            select(BuilderWorkflowProposal)
            .where(
                BuilderWorkflowProposal.requirement_id == proposal.requirement_id,
                BuilderWorkflowProposal.status == ProposalStatus.submitted.value,
                BuilderWorkflowProposal.id != proposal.id,
            )
            .with_for_update()
        )
    ).all()
    for old in older:
        old.status = ProposalStatus.superseded.value
        old.note = f"superseded by revision {proposal.revision} ({proposal.id})"
        audit.record(
            db,
            "builder_proposal_superseded",
            client,
            actor_user_id=requested_by.id,
            details={
                "proposal_id": str(old.id),
                "approval_id": str(old.approval_request_id),
                "superseded_by": str(proposal.id),
            },
        )

    plan = artifacts["plan"]
    side = sorted(set(artifacts["side_effects"].values()))
    perms = json.loads(artifacts["permissions"])  # canonical JSON text of a sorted list
    summary = (
        f"Publish builder workflow {wid} (revision {proposal.revision}, {len(defn.steps)} "
        f"steps, {len(plan['pins'])} plugins; side effects: {', '.join(side) or 'none'}; "
        f"permissions: {', '.join(perms) or 'none'}; published to the shared workflow "
        f"catalogue, reused at zero tokens for its owner's matching requirements) for: "
        f"{requirement.text[:160]}"
    )
    req = await gate.request(
        KIND_WORKFLOW,
        f"proposal:{proposal.id}",
        {
            "proposal_id": str(proposal.id),
            "requirement_id": str(proposal.requirement_id),
            "owner_user_id": str(proposal.owner_user_id),
            "definition_sha256": plan["definition_sha256"],
            "proposal_definition_sha256": proposal.definition_sha256,
            "plan_sha256": plan["plan_sha256"],
            "workflow_id_to_publish": wid,
        },
        None,
        artifacts=artifacts,
        requested_by=requested_by.id,
        client=client,
        db=db,
        summary=summary,
    )
    proposal.status = ProposalStatus.submitted.value
    proposal.approval_request_id = req.id
    proposal.note = None
    await db.flush()
    audit.record(
        db,
        "builder_workflow_submitted",
        client,
        actor_user_id=requested_by.id,
        details={
            "proposal_id": str(proposal.id),
            "approval_id": str(req.id),
            "workflow_id": wid,
            "plan_sha256": plan["plan_sha256"],
            "superseded": [str(o.id) for o in older],
        },
    )
    return req


# --- generated plugins ------------------------------------------------------------------------

_LIFECYCLE_STAGE = {
    Lifecycle.draft.value: PluginStage.sandbox_validation_pending,
    Lifecycle.validated.value: PluginStage.sandbox_validation_passed,
    Lifecycle.pending_approval.value: PluginStage.approval_pending,
    Lifecycle.approved.value: PluginStage.approved,
    Lifecycle.active.value: PluginStage.active,
    Lifecycle.disabled.value: PluginStage.disabled,
    Lifecycle.deprecated.value: PluginStage.deprecated,
    Lifecycle.revoked.value: PluginStage.revoked,
}


def plugin_stage(
    proposal: BuilderPluginProposal, version_row: PluginVersion | None, *, sandbox_available: bool
) -> PluginStage:
    """The logical stage, derived (never trusted from the stored `stage` column, except the
    terminal rejected/superseded marks). A registry `draft` is `sandbox_validation_pending`
    whatever `sandbox_available` says: only recorded sandbox evidence moves it on."""
    del sandbox_available  # availability never stands in for evidence
    if proposal.stage in (PluginStage.rejected.value, PluginStage.superseded.value):
        return PluginStage(proposal.stage)
    if proposal.registry_plugin_id:
        if version_row is None or (
            version_row.plugin_id != proposal.registry_plugin_id
            or version_row.version != proposal.registry_version
        ):
            return PluginStage.draft_registered
        return _LIFECYCLE_STAGE.get(version_row.lifecycle, PluginStage.draft_registered)
    if not proposal.files:
        return PluginStage.generation_failed if proposal.error_code else PluginStage.spec_ready
    if not proposal.static_report:
        return PluginStage.generated
    return (
        PluginStage.static_passed
        if proposal.static_report.get("passed") is True
        else PluginStage.static_failed
    )


ReportVerifier = Callable[[StaticReport], bool]


def _manifest_problems(m: validation.Manifest, spec: Mapping[str, Any]) -> list[str]:
    """The server-built manifest rules of a generated plugin (docs §1.6.2)."""
    p: list[str] = []
    if m.trust != "untrusted":
        p.append("trust must be untrusted")
    if m.creation_method != "ai_generated":
        p.append("creation_method must be ai_generated")
    if m.ai_usage != "none":
        p.append("ai_usage must be none")
    if m.network.value != "none" or m.network_hosts:
        p.append("network must be none")
    if m.filesystem.value != "none":
        p.append("filesystem must be none")
    if m.secret_refs:
        p.append("no secrets")
    if m.permissions:
        p.append("no permissions")
    if m.side_effect.value != "none":
        p.append("side_effect must be none")
    if m.approval_required:
        p.append("approval_required must be false")
    if m.plugin_id != spec.get("plugin_id") or m.version != spec.get("version"):
        p.append("manifest id/version differ from the capability spec")
    return p


async def register_plugin_draft(
    db: AsyncSession,
    proposal: BuilderPluginProposal,
    *,
    actor: str,
    actor_user_id: uuid.UUID | None,
    client: ClientInfo,
    settings: Settings,
    is_admin: bool,
    verify_report: ReportVerifier,
) -> PluginVersion:
    """Import a statically validated package as a registry `draft` (admins only), in the
    caller's transaction. Nothing is imported as code or executed. Raises LifecycleError."""
    if not is_admin:
        raise LifecycleError(403, "admin_required", "only an admin registers a generated plugin")
    locked = await db.scalar(
        select(BuilderPluginProposal)
        .where(BuilderPluginProposal.id == proposal.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise LifecycleError(404, "not_found", "no such plugin proposal")
    proposal = locked
    if proposal.registry_plugin_id:  # already registered: return it (idempotent)
        row = await registry.get_version(
            db, proposal.registry_plugin_id, proposal.registry_version or ""
        )
        if row is None:
            raise LifecycleError(409, "registry_row_missing", "the registered draft is missing")
        return row
    stage = plugin_stage(proposal, None, sandbox_available=False)
    if stage is not PluginStage.static_passed:
        raise LifecycleError(409, "not_static_passed", f"the proposal is {stage.value}")
    try:
        report = StaticReport.model_validate(proposal.static_report)
    except ValidationError:
        raise LifecycleError(409, "static_report_invalid", "unreadable static report") from None
    verified = verify_report(report)
    if inspect.isawaitable(verified):  # pragma: no cover - defensive
        verified = await verified
    if verified is not True or not report.passed:
        raise LifecycleError(409, "static_report_invalid", "the static report does not verify")
    if proposal.bundle is None or not proposal.bundle_sha256:
        raise LifecycleError(409, "no_bundle", "the proposal has no bundle")
    actual = validation.sha256_hex(bytes(proposal.bundle))
    if not (report.bundle_sha256 == proposal.bundle_sha256 == actual):
        raise LifecycleError(409, "bundle_mismatch", "the report is for another bundle")
    try:
        bundle = validation.parse_bundle(bytes(proposal.bundle))
    except validation.BundleError as exc:
        raise LifecycleError(409, "bad_bundle", exc.code) from None
    if problems := _manifest_problems(bundle.manifest, proposal.spec or {}):
        raise LifecycleError(409, "manifest_not_allowed", "; ".join(problems[:5]))

    async with db.begin_nested():  # anything below that raises rolls the import back
        try:
            row, _created = await registry.import_bundle(
                db,
                bundle,
                actor=actor,
                actor_user_id=actor_user_id,
                client=client,
                sandbox_image=settings.SANDBOX_IMAGE or None,
            )
        except registry.VersionConflict:
            raise LifecycleError(
                409, "version_conflict", "another bundle holds this id@version"
            ) from None
        except registry.RegistryError as exc:
            raise LifecycleError(409, exc.code, exc.message) from None
        wrong = [
            f"{col}={getattr(row, col)}"
            for col, want in (
                ("trust", "untrusted"),
                ("creation_method", "ai_generated"),
                ("execution_mode", "sandbox"),
                ("lifecycle", Lifecycle.draft.value),
                ("artifact_sha256", actual),
            )
            if getattr(row, col) != want
        ]
        if wrong:
            raise LifecycleError(409, "registry_row_unexpected", ", ".join(wrong))
        proposal.registry_plugin_id = row.plugin_id
        proposal.registry_version = row.version
        proposal.stage = PluginStage.draft_registered.value
        await db.flush()
        proposal.stage = plugin_stage(proposal, row, sandbox_available=False).value
        await db.flush()
        audit.record(
            db,
            "builder_plugin_registered",
            client,
            actor_user_id=actor_user_id,
            details={
                "plugin_proposal_id": str(proposal.id),
                "plugin": f"{row.plugin_id}@{row.version}",
                "artifact_sha256": row.artifact_sha256,
                "static_report_digest": report.digest,
            },
        )
    return row


# --- sandbox ----------------------------------------------------------------------------------


async def sandbox_status(app_state: Any, settings: Settings) -> dict[str, Any]:
    """{available, reason}: available only with a configured runner, SANDBOX_ENABLED and
    runsc (gVisor) isolation reported by the runner. Starts nothing."""
    from app.runtime.policy import Isolation

    if not settings.SANDBOX_ENABLED:
        return {"available": False, "reason": "sandbox_disabled: SANDBOX_ENABLED is false"}
    runner = getattr(app_state, "sandbox_runner", None)
    if runner is None:
        return {"available": False, "reason": "sandbox_runner_not_configured"}
    try:
        have = runner.available_isolation()
        if inspect.isawaitable(have):
            have = await have
    except Exception as exc:  # a probe failure is "unavailable", never an error
        return {"available": False, "reason": f"isolation_probe_failed: {type(exc).__name__}"}
    if have is None:
        return {"available": False, "reason": "isolation_unavailable: no sandbox isolation"}
    if have != Isolation.runsc:
        return {
            "available": False,
            "reason": f"isolation_insufficient: {getattr(have, 'value', have)} available, "
            "runsc (gVisor) required",
        }
    return {"available": True, "reason": "runsc"}


register_builder_approvals()

__all__ = [
    "ARTIFACT_NAMES",
    "KIND_WORKFLOW",
    "LifecycleError",
    "ReportVerifier",
    "plugin_stage",
    "publish_workflow_id",
    "register_builder_approvals",
    "register_plugin_draft",
    "request_problems",
    "sandbox_status",
    "slugify",
    "submit_workflow",
]
