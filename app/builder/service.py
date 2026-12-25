"""Phase 4 builder service: the integration of the workstreams behind /api/v1/builder.

Every function runs in the caller's session and transaction; the API commits. Rules:
- Rows belong to their owner: another user's id is `not_found` (admins included).
- Every write carries an Idempotency-Key (builder.write_requests): a replay with the same
  body returns the stored result (`created=False`); another body under the key is 409.
- Python first: resolution, reuse, composition, validation, specs, static validation and the
  approval binding are deterministic. A model is called only for `mode=ai` designs and plugin
  generation, only when the resolution says AI is needed, the user allowed it
  (`ai_mode=allowed`) and every gate passes. A needed call that is blocked is recorded.
- Generated code is data: it is never imported or run here. Executable tests and activation
  need the approved sandbox (gVisor), which is not available: the stage stays
  `sandbox_validation_pending` at most.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.builder import composer, designer, generator, lifecycle, resolver
from app.builder import static_validation as sv
from app.builder.ai_types import BuilderAiLike
from app.builder.contracts import (
    AiBlock,
    AiMode,
    CapabilitySpec,
    CompileProblem,
    CompileReport,
    PluginPackage,
    PluginStage,
    ProposalOrigin,
    ProposalStatus,
    Provenance,
    Resolution,
    StaticReport,
)
from app.builder.settings import BuilderSettings
from app.core.config import Settings
from app.models.approvals import ApprovalRequest
from app.models.auth import User
from app.models.builder import (
    BuilderAiCall,
    BuilderPluginProposal,
    BuilderRequirement,
    BuilderWorkflowProposal,
    BuilderWriteRequest,
)
from app.models.orch import OrchTask
from app.models.plugins import PluginVersion
from app.plugins import registry, workflows
from app.plugins.catalogue import load_builtin_catalogue
from app.plugins.redact import digest
from app.plugins.workflows import WorkflowDefinition, WorkflowError
from app.services.approvals import ApprovalGate
from app.services.audit import ClientInfo

# Spec fields a user may edit before generation (never permissions, schemas' openness, ids).
SPEC_EDITABLE = frozenset({"name", "description", "acceptance_criteria", "examples", "limits"})
# Proposal statuses a new revision replaces.
REPLACEABLE = frozenset({ProposalStatus.invalid, ProposalStatus.valid, ProposalStatus.blocked})


class BuilderError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def _not_found(what: str) -> BuilderError:
    return BuilderError(404, "not_found", f"{what} not found")


@dataclass
class Ctx:
    db: AsyncSession
    user: User
    is_admin: bool
    settings: Settings
    builder: BuilderSettings
    ai: BuilderAiLike
    app_state: Any
    client: ClientInfo

    @property
    def user_id(self) -> uuid.UUID:
        return self.user.id


# --------------------------------------------------------------------------- idempotency


async def replayed(ctx: Ctx, key: str, action: str, body: Any) -> tuple[str, uuid.UUID | None]:
    """(request digest, the stored result id of an identical earlier request, or None).
    The same key with another action or body is 409 `idempotency_key_reused`."""
    d = digest({"action": action, "body": body})
    prior = await ctx.db.scalar(
        select(BuilderWriteRequest).where(
            BuilderWriteRequest.owner_user_id == ctx.user_id,
            BuilderWriteRequest.idempotency_key == key,
        )
    )
    if prior is None:
        return d, None
    if prior.action != action or prior.request_digest != d:
        raise BuilderError(
            409, "idempotency_key_reused", "this Idempotency-Key was used for another request"
        )
    return d, prior.result_id


async def remember(
    ctx: Ctx, key: str, action: str, request_digest: str, kind: str, result_id: uuid.UUID
) -> None:
    ctx.db.add(
        BuilderWriteRequest(
            owner_user_id=ctx.user_id,
            idempotency_key=key,
            action=action,
            request_digest=request_digest,
            result_kind=kind,
            result_id=result_id,
        )
    )
    try:
        await ctx.db.flush()
    except IntegrityError:  # a concurrent twin won the key: the caller retries and replays
        raise BuilderError(
            409, "idempotency_key_in_use", "this Idempotency-Key is being used; retry"
        ) from None


# --------------------------------------------------------------------------- ownership


async def requirement(ctx: Ctx, rid: uuid.UUID) -> BuilderRequirement:
    row = await ctx.db.get(BuilderRequirement, rid)
    if row is None or row.owner_user_id != ctx.user_id:
        raise _not_found("requirement")
    return row


async def proposal(ctx: Ctx, pid: uuid.UUID) -> BuilderWorkflowProposal:
    row = await ctx.db.get(BuilderWorkflowProposal, pid)
    if row is None or row.owner_user_id != ctx.user_id:
        raise _not_found("proposal")
    return row


async def plugin_proposal(ctx: Ctx, pid: uuid.UUID) -> BuilderPluginProposal:
    row = await ctx.db.get(BuilderPluginProposal, pid)
    if row is None or row.owner_user_id != ctx.user_id:
        raise _not_found("plugin proposal")
    return row


# --------------------------------------------------------------------------- status


async def sandbox(ctx: Ctx) -> dict[str, Any]:
    return await lifecycle.sandbox_status(ctx.app_state, ctx.settings)


async def status(ctx: Ctx) -> dict[str, Any]:
    bs = ctx.builder
    block = await ctx.ai.block(ctx.db, user_id=ctx.user_id, ai_mode=AiMode.allowed)
    spent: str | None = None
    gw = getattr(ctx.ai, "gateway", None)
    if gw is not None:
        try:
            rows = await gw.store.spend()
            total = sum((Decimal(str(r.cost_usd)) for r in rows if r.budget == "builder"),
                        Decimal(0))  # fmt: skip
            spent = str(total)
        except Exception:  # spend unknown: never shown as 0
            spent = None
    model = None
    if hasattr(ctx.ai, "model_requested"):
        model = ctx.ai.model_requested() or None
    return {
        "enabled": bs.BUILDER_ENABLED,
        "ai_enabled": bs.BUILDER_AI_ENABLED,
        "ai_block": block,
        "ai_model": model,
        "budget_usd": str(bs.BUILDER_AI_BUDGET_USD),
        "budget_spent_usd": spent,
        "sandbox": await sandbox(ctx),
        "max_attempts": bs.BUILDER_AI_MAX_ATTEMPTS,
    }


# --------------------------------------------------------------------------- requirements


def _check_input(ctx: Ctx, text: str, params: dict[str, Any]) -> None:
    if len(text) > ctx.builder.BUILDER_REQUIREMENT_MAX_CHARS:
        raise BuilderError(
            422, "requirement_too_long",
            f"at most {ctx.builder.BUILDER_REQUIREMENT_MAX_CHARS} characters",
        )  # fmt: skip
    if len(params) > ctx.builder.BUILDER_MAX_PARAMS:
        raise BuilderError(
            422, "too_many_params", f"at most {ctx.builder.BUILDER_MAX_PARAMS} parameters"
        )
    if len(repr(params)) > 2_000_000:
        raise BuilderError(422, "params_too_large", "parameters are too large")


async def resolve_text(ctx: Ctx, text: str, params: dict[str, Any], ai_mode: AiMode) -> Resolution:
    block = await ctx.ai.block(ctx.db, user_id=ctx.user_id, ai_mode=ai_mode)
    return await resolver.resolve(
        ctx.db, text=text, params=params, ai_mode=ai_mode, user_id=ctx.user_id,
        ai_block=block, settings=ctx.builder,
    )  # fmt: skip


async def create_requirement(
    ctx: Ctx, *, text: str, params: dict[str, Any], ai_mode: AiMode, key: str
) -> tuple[BuilderRequirement, bool]:
    text = text.strip()
    if not text:
        raise BuilderError(422, "requirement_empty", "describe what the agent should do")
    _check_input(ctx, text, params)
    body = {"text": text, "params": params, "ai_mode": AiMode(ai_mode).value}
    d, prior = await replayed(ctx, key, "create_requirement", body)
    if prior is not None:
        return await requirement(ctx, prior), False
    res = await resolve_text(ctx, text, params, AiMode(ai_mode))
    row = BuilderRequirement(
        id=uuid.uuid4(),
        owner_user_id=ctx.user_id,
        idempotency_key=key,
        request_digest=d,
        text=text,
        params=params,
        ai_mode=AiMode(ai_mode).value,
        requirement_key=res.requirement_key,
        outcome=res.outcome.value,
        resolution=res.model_dump(mode="json"),
        correlation_id=uuid.uuid4(),
    )
    ctx.db.add(row)
    await ctx.db.flush()
    await remember(ctx, key, "create_requirement", d, "requirement", row.id)
    return row, True


def resolution_of(row: BuilderRequirement) -> Resolution:
    return Resolution.model_validate(row.resolution)


async def list_requirements(ctx: Ctx, *, limit: int, offset: int) -> tuple[list[Any], int]:
    q = select(BuilderRequirement).where(BuilderRequirement.owner_user_id == ctx.user_id)
    total = await ctx.db.scalar(select(func.count()).select_from(q.subquery()))
    rows = (
        (
            await ctx.db.execute(
                q.order_by(BuilderRequirement.created_at.desc()).limit(limit).offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return list(rows), int(total or 0)


async def proposals_of(ctx: Ctx, rid: uuid.UUID) -> list[BuilderWorkflowProposal]:
    rows = await ctx.db.execute(
        select(BuilderWorkflowProposal)
        .where(
            BuilderWorkflowProposal.requirement_id == rid,
            BuilderWorkflowProposal.owner_user_id == ctx.user_id,
        )
        .order_by(BuilderWorkflowProposal.revision)
    )
    return list(rows.scalars().all())


async def plugin_proposals_of(ctx: Ctx, rid: uuid.UUID) -> list[BuilderPluginProposal]:
    rows = await ctx.db.execute(
        select(BuilderPluginProposal)
        .where(
            BuilderPluginProposal.requirement_id == rid,
            BuilderPluginProposal.owner_user_id == ctx.user_id,
        )
        .order_by(BuilderPluginProposal.gap_key, BuilderPluginProposal.revision)
    )
    return list(rows.scalars().all())


async def ai_calls(
    ctx: Ctx,
    *,
    requirement_id: uuid.UUID | None = None,
    workflow_proposal_id: uuid.UUID | None = None,
    plugin_proposal_id: uuid.UUID | None = None,
) -> list[BuilderAiCall]:
    q = select(BuilderAiCall).where(BuilderAiCall.owner_user_id == ctx.user_id)
    if requirement_id is not None:
        q = q.where(BuilderAiCall.requirement_id == requirement_id)
    if workflow_proposal_id is not None:
        q = q.where(BuilderAiCall.workflow_proposal_id == workflow_proposal_id)
    if plugin_proposal_id is not None:
        q = q.where(BuilderAiCall.plugin_proposal_id == plugin_proposal_id)
    return list((await ctx.db.execute(q.order_by(BuilderAiCall.id))).scalars().all())


def summarize_calls(rows: Iterable[BuilderAiCall]) -> dict[str, Any]:
    """Counts and known sums; an unknown figure makes its total unknown (None), never 0."""
    rows = list(rows)
    sent = [r for r in rows if r.result != "blocked"]

    def total(attr: str) -> int | None:
        vals = [getattr(r, attr) for r in sent]
        return None if any(v is None for v in vals) else sum(int(v) for v in vals)

    known = [r for r in sent if r.cost_known and r.cost_usd is not None]
    unknown = len(sent) - len(known)
    cost = sum((Decimal(str(r.cost_usd)) for r in known), Decimal(0))
    by_purpose: dict[str, int] = {}
    for r in sent:
        by_purpose[r.purpose] = by_purpose.get(r.purpose, 0) + 1
    return {
        "calls": len(sent),
        "blocked": len(rows) - len(sent),
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "cost_usd": None if unknown else str(cost),
        "unknown_cost_calls": unknown,
        "by_purpose": by_purpose,
    }


# --------------------------------------------------------------------------- workflow proposals


async def _next_revision(ctx: Ctx, rid: uuid.UUID) -> int:
    n = await ctx.db.scalar(
        select(func.max(BuilderWorkflowProposal.revision)).where(
            BuilderWorkflowProposal.requirement_id == rid
        )
    )
    return int(n or 0) + 1


async def _validate_v2(ctx: Ctx, definition: Any, *, builder_policy: bool) -> CompileReport:
    return await composer.validate_definition(
        ctx.db, definition, settings=ctx.settings,
        generated_namespace=ctx.builder.BUILDER_GENERATED_NAMESPACE,
        builder_policy=builder_policy,
    )  # fmt: skip


async def _validate_v1(ctx: Ctx, definition: dict[str, Any]) -> CompileReport:
    """A published v1 (sequential) workflow, rechecked with the v1 validator (pins
    registered and active, configs valid). The v2 graph compiler does not apply to it."""
    try:
        defn = WorkflowDefinition.model_validate(definition)
        await workflows.validate_definition(ctx.db, defn, settings=ctx.settings)
    except ValidationError as exc:
        return CompileReport(ok=False, problems=[
            CompileProblem(code="invalid_definition", message=str(exc)[:300])
        ])  # fmt: skip
    except WorkflowError as exc:
        return CompileReport(
            ok=False, problems=[CompileProblem(code=exc.code, message=exc.message[:300])]
        )
    pins = sorted({s.plugin for s in defn.steps})
    return CompileReport(
        ok=True,
        definition_sha256=workflows.definition_sha(defn),
        levels=[[s.key] for s in defn.steps],
        plugins=pins,
        python_only=True,
    )


def _status(report: CompileReport) -> ProposalStatus:
    return composer.proposal_status(report)


async def _insert_proposal(
    ctx: Ctx,
    req: BuilderRequirement,
    *,
    origin: ProposalOrigin,
    definition: dict[str, Any],
    report: CompileReport,
    status: ProposalStatus,
    parent: BuilderWorkflowProposal | None = None,
    context_sha256: str | None = None,
    reused: tuple[str, int] | None = None,
    note: str | None = None,
    supersede: Iterable[BuilderWorkflowProposal] = (),
) -> BuilderWorkflowProposal:
    sha = report.definition_sha256 or digest(definition)
    row = BuilderWorkflowProposal(
        id=uuid.uuid4(),
        requirement_id=req.id,
        owner_user_id=ctx.user_id,
        revision=await _next_revision(ctx, req.id),
        parent_id=parent.id if parent is not None else None,
        origin=origin.value,
        definition=definition,
        definition_sha256=sha,
        compile=report.model_dump(mode="json"),
        context_sha256=context_sha256,
        reused_workflow_id=reused[0] if reused else None,
        reused_version=reused[1] if reused else None,
        status=status.value,
        note=(note or None) and note[:500],
    )
    ctx.db.add(row)
    for old in supersede:
        if ProposalStatus(old.status) in REPLACEABLE:
            old.status = ProposalStatus.superseded.value
    await ctx.db.flush()
    return row


async def create_proposal(
    ctx: Ctx,
    rid: uuid.UUID,
    *,
    mode: Literal["reuse", "compose", "ai"],
    workflow_id: str | None,
    workflow_version: int | None,
    params: dict[str, Any],
    key: str,
) -> tuple[BuilderWorkflowProposal, bool]:
    req = await requirement(ctx, rid)
    _check_input(ctx, req.text, params)
    body = {"rid": str(rid), "mode": mode, "workflow_id": workflow_id,
            "workflow_version": workflow_version, "params": params}  # fmt: skip
    d, prior = await replayed(ctx, key, "create_proposal", body)
    if prior is not None:
        return await proposal(ctx, prior), False
    res = resolution_of(req)
    merged = {**(req.params or {}), **params}
    existing = await proposals_of(ctx, req.id)
    if mode == "reuse":
        row = await _reuse(ctx, req, res, workflow_id, workflow_version, merged, existing)
    elif mode == "compose":
        row = await _compose(ctx, req, res, merged, existing)
    else:
        row = await _design(ctx, req, res, merged, existing)
    await remember(ctx, key, "create_proposal", d, "workflow_proposal", row.id)
    return row, True


async def _reuse(
    ctx: Ctx,
    req: BuilderRequirement,
    res: Resolution,
    workflow_id: str | None,
    workflow_version: int | None,
    params: dict[str, Any],
    existing: list[BuilderWorkflowProposal],
) -> BuilderWorkflowProposal:
    matches = [m for m in res.workflows if m.via in ("mapping", "pattern")]
    if workflow_id is not None:
        matches = [m for m in res.workflows if m.workflow_id == workflow_id
                   and (workflow_version is None or m.version == workflow_version)]  # fmt: skip
    if not matches:
        raise BuilderError(409, "no_reusable_workflow",
                           "the resolution found no approved workflow to reuse")  # fmt: skip
    m = max(matches, key=lambda x: x.score)
    version = await workflows.get_version(ctx.db, m.workflow_id, m.version)
    if version is None:
        raise BuilderError(409, "workflow_version_missing", f"{m.workflow_id} v{m.version}")
    definition = dict(version.definition)
    if int(definition.get("schema_version", 1)) == 2:
        report = await _validate_v2(ctx, definition, builder_policy=False)
    else:
        report = await _validate_v1(ctx, definition)
    missing = [i for i in m.missing_inputs if i not in params]
    note = f"reuse of the published {m.workflow_id} v{m.version} (no approval needed, 0 AI)"
    if missing:
        note += f"; run inputs still needed: {', '.join(missing)}"
    return await _insert_proposal(
        ctx, req, origin=ProposalOrigin.reuse, definition=definition, report=report,
        status=_status(report), reused=(m.workflow_id, m.version), note=note,
        supersede=existing,
    )  # fmt: skip


async def _compose(
    ctx: Ctx,
    req: BuilderRequirement,
    res: Resolution,
    params: dict[str, Any],
    existing: list[BuilderWorkflowProposal],
) -> BuilderWorkflowProposal:
    facts = await composer.load_plugin_facts(ctx.db)
    # Neutral title and description: a published workflow is visible in the shared catalogue,
    # so the requester's text is not copied into it (the user may still edit the title).
    plan = composer.compose_plan(
        res, params=params, plugins=facts, title="Agent Builder workflow",
        description="Composed deterministically by the Agent Builder from approved plugins.",
    )  # fmt: skip
    if plan.definition is None:
        raise BuilderError(
            422, "cannot_compose",
            "no deterministic composition: see missing parameters and problems",
            missing_params=[p.model_dump(mode="json") for p in plan.missing],
            problems=[p.model_dump(mode="json") for p in plan.problems],
            gaps=[g.model_dump(mode="json") for g in res.gaps],
        )  # fmt: skip
    report = await _validate_v2(ctx, plan.definition, builder_policy=True)
    return await _insert_proposal(
        ctx, req, origin=ProposalOrigin.compose, definition=plan.definition, report=report,
        status=_status(report), note="deterministic composition (0 AI)", supersede=existing,
    )  # fmt: skip


async def _design(
    ctx: Ctx,
    req: BuilderRequirement,
    res: Resolution,
    params: dict[str, Any],
    existing: list[BuilderWorkflowProposal],
) -> BuilderWorkflowProposal:
    if not res.ai.needed:
        raise BuilderError(
            409, "ai_not_needed",
            "a deterministic path exists (reuse or compose); no model call is made",
            outcome=res.outcome.value,
        )  # fmt: skip
    facts = await composer.load_plugin_facts(ctx.db)
    result = await designer.design(
        ctx.db, ctx.ai, user_id=ctx.user_id, ai_mode=AiMode(req.ai_mode),
        requirement_id=req.id, correlation_id=req.correlation_id, resolution=res,
        plugins=facts, settings=ctx.settings, builder=ctx.builder,
        requirement_text=req.text, params=params,
    )  # fmt: skip
    if result.refused is not None:
        if result.refused in AiBlock.__members__ and not result.call_ids:
            await ctx.ai.record_block(
                ctx.db, user_id=ctx.user_id, purpose="workflow_generation",
                reason=_reason(res), block=AiBlock(result.refused), requirement_id=req.id,
                correlation_id=req.correlation_id,
            )  # fmt: skip
        raise BuilderError(409, "ai_refused", f"no model call: {result.refused}",
                           ai_block=result.refused, call_ids=result.call_ids)  # fmt: skip
    if result.definition is None or result.report is None:
        raise BuilderError(
            422, "design_failed", f"no valid design after {result.attempts} attempt(s)",
            call_ids=result.call_ids,
            problems=[p.model_dump(mode="json") for p in (result.report.problems
                                                           if result.report else [])],
        )  # fmt: skip
    note = (
        f"AI design reused from proposal {result.reused_proposal_id} (0 tokens)"
        if result.reused_proposal_id
        else f"AI design after {result.attempts} attempt(s)"
    )
    row = await _insert_proposal(
        ctx, req, origin=ProposalOrigin.ai, definition=result.definition, report=result.report,
        status=_status(result.report), context_sha256=result.context_sha256, note=note,
        supersede=existing,
    )  # fmt: skip
    # Link this design's calls to the proposal they produced (rows of this requirement).
    for call in await ai_calls(ctx, requirement_id=req.id):
        if call.id in result.call_ids and call.workflow_proposal_id is None:
            call.workflow_proposal_id = row.id
    await ctx.db.flush()
    return row


def _reason(res: Resolution) -> str:
    reasons = [r.value if hasattr(r, "value") else str(r) for r in res.ai.reasons]
    return ", ".join(reasons) or "workflow design"


async def revise_proposal(
    ctx: Ctx,
    pid: uuid.UUID,
    *,
    definition: dict[str, Any] | None,
    patch: dict[str, Any] | None,
    note: str | None,
    key: str,
) -> tuple[BuilderWorkflowProposal, bool]:
    base = await proposal(ctx, pid)
    if (definition is None) == (patch is None):
        raise BuilderError(422, "invalid_edit", "give either a definition or a patch")
    body = {"pid": str(pid), "definition": definition, "patch": patch, "note": note}
    d, prior = await replayed(ctx, key, "revise_proposal", body)
    if prior is not None:
        return await proposal(ctx, prior), False
    if ProposalStatus(base.status) not in REPLACEABLE:
        raise BuilderError(409, "proposal_not_editable", f"a {base.status} proposal is final")
    if patch is not None:
        try:
            definition = composer.apply_edit(base.definition, patch)
        except composer.EditError as exc:
            raise BuilderError(422, exc.code, str(exc)) from None
    assert definition is not None
    req = await requirement(ctx, base.requirement_id)
    report = await _validate_v2(ctx, definition, builder_policy=True)
    row = await _insert_proposal(
        ctx, req, origin=ProposalOrigin.edit, definition=definition, report=report,
        status=_status(report), parent=base, note=note or "user edit",
        supersede=await proposals_of(ctx, req.id),
    )  # fmt: skip
    await remember(ctx, key, "revise_proposal", d, "workflow_proposal", row.id)
    return row, True


async def submit(
    ctx: Ctx, pid: uuid.UUID, *, key: str, gate: ApprovalGate
) -> tuple[BuilderWorkflowProposal, ApprovalRequest, bool]:
    row = await proposal(ctx, pid)
    d, prior = await replayed(ctx, key, "submit_proposal", {"pid": str(pid)})
    if prior is not None:
        req = await ctx.db.get(ApprovalRequest, prior)
        assert req is not None
        return row, req, False
    try:
        approval = await lifecycle.submit_workflow(
            ctx.db, gate, row, requested_by=ctx.user, client=ctx.client,
            settings=ctx.settings, builder=ctx.builder,
        )  # fmt: skip
    except lifecycle.LifecycleError as exc:
        raise BuilderError(exc.status, exc.code, exc.message) from None
    await remember(ctx, key, "submit_proposal", d, "approval_request", approval.id)
    return row, approval, True


async def approval_status(ctx: Ctx, request_id: uuid.UUID | None) -> str | None:
    if request_id is None:
        return None
    req = await ctx.db.get(ApprovalRequest, request_id)
    return req.status if req is not None else None


# --------------------------------------------------------------------------- plugin proposals


def builtin_ids() -> frozenset[str]:
    return frozenset(s.plugin_id for s in load_builtin_catalogue())


async def reserved_ids(ctx: Ctx) -> frozenset[str]:
    ids = set(builtin_ids())
    ids |= set((await ctx.db.execute(select(PluginVersion.plugin_id).distinct())).scalars())
    return frozenset(ids)


async def create_spec(
    ctx: Ctx, rid: uuid.UUID, gap_key: str, *, overrides: dict[str, Any], key: str
) -> tuple[BuilderPluginProposal, bool]:
    req = await requirement(ctx, rid)
    res = resolution_of(req)
    gap = next((g for g in res.gaps if g.key == gap_key), None)
    if gap is None:
        raise _not_found("capability gap")
    bad = sorted(set(overrides) - SPEC_EDITABLE)
    if bad:
        raise BuilderError(422, "spec_field_not_editable", f"not editable: {', '.join(bad)}")
    body = {"rid": str(rid), "gap": gap_key, "overrides": overrides}
    d, prior = await replayed(ctx, key, "create_spec", body)
    if prior is not None:
        return await plugin_proposal(ctx, prior), False
    searched = sorted({n.capability for n in res.needs} | {gap.capability})
    available = [n.capability for n in res.needs if n.status == "available"]
    try:
        spec = generator.spec_for_gap(
            gap, namespace=ctx.builder.BUILDER_GENERATED_NAMESPACE, requirement_text=req.text,
            searched=searched,
            composition_considered=(
                "available capabilities considered first: " + ", ".join(available)
                if available else "no available capability composes into it"
            ),
            reserved_ids=await reserved_ids(ctx), builtin_ids=builtin_ids(),
        )  # fmt: skip
        if overrides:
            spec = CapabilitySpec.model_validate({**spec.model_dump(mode="json"), **overrides})
    except generator.GenerationFailed as exc:
        raise BuilderError(409 if isinstance(exc, generator.GenerationRefused) else 422,
                           exc.code, str(exc), details=exc.details) from None  # fmt: skip
    except ValidationError as exc:
        raise BuilderError(422, "spec_invalid", "the edited specification is invalid",
                           problems=[e["msg"] for e in exc.errors()][:20]) from None  # fmt: skip
    sha = generator.spec_sha256(spec)
    dup = await ctx.db.scalar(
        select(BuilderPluginProposal)
        .where(
            BuilderPluginProposal.owner_user_id == ctx.user_id,
            BuilderPluginProposal.spec_sha256 == sha,
            BuilderPluginProposal.stage.not_in(
                [PluginStage.rejected.value, PluginStage.superseded.value]
            ),
        )
        .order_by(BuilderPluginProposal.created_at.desc())
        .limit(1)
    )
    if dup is not None:  # duplicate prevention: the same spec is never generated twice
        await remember(ctx, key, "create_spec", d, "plugin_proposal", dup.id)
        return dup, False
    rev = await ctx.db.scalar(
        select(func.max(BuilderPluginProposal.revision)).where(
            BuilderPluginProposal.requirement_id == req.id,
            BuilderPluginProposal.gap_key == gap_key,
        )
    )
    row = BuilderPluginProposal(
        id=uuid.uuid4(), requirement_id=req.id, owner_user_id=ctx.user_id, gap_key=gap_key,
        revision=int(rev or 0) + 1, spec=spec.model_dump(mode="json"), spec_sha256=sha,
        stage=PluginStage.spec_ready.value,
    )  # fmt: skip
    ctx.db.add(row)
    await ctx.db.flush()
    await remember(ctx, key, "create_spec", d, "plugin_proposal", row.id)
    return row, True


def package_of(row: BuilderPluginProposal) -> PluginPackage | None:
    if row.files is None or row.manifest is None or row.bundle_sha256 is None:
        return None
    return PluginPackage(
        files=row.files, manifest=row.manifest, provenance=Provenance.model_validate(
            row.provenance or {}
        ), bundle_sha256=row.bundle_sha256, bundle_bytes=len(row.bundle or b""),
    )  # fmt: skip


async def _revalidate(ctx: Ctx, row: BuilderPluginProposal) -> StaticReport | None:
    """Static validation re-run on the stored package (never trusts the stored verdict)."""
    pkg = package_of(row)
    if pkg is None:
        return None
    return sv.validate_package(
        pkg, CapabilitySpec.model_validate(row.spec), settings=ctx.builder,
        builtin_ids=frozenset(s.plugin_id for s in load_builtin_catalogue()),
        bundle_bytes=row.bundle,
    )  # fmt: skip


async def generate(ctx: Ctx, pid: uuid.UUID, *, key: str) -> tuple[BuilderPluginProposal, bool]:
    row = await plugin_proposal(ctx, pid)
    d, prior = await replayed(ctx, key, "generate_plugin", {"pid": str(pid)})
    if prior is not None:
        return await plugin_proposal(ctx, prior), False
    if row.stage not in (PluginStage.spec_ready.value, PluginStage.generation_failed.value,
                         PluginStage.static_failed.value):  # fmt: skip
        raise BuilderError(409, "not_generatable", f"a {row.stage} plugin proposal")
    req = await requirement(ctx, row.requirement_id)
    blocked = await ctx.ai.block(ctx.db, user_id=ctx.user_id, ai_mode=AiMode(req.ai_mode))
    if blocked is not None:  # checked before any prompt or revision exists
        await ctx.ai.record_block(
            ctx.db, user_id=ctx.user_id, purpose="capability_generation",
            reason=f"missing capability {row.gap_key}", block=blocked, requirement_id=req.id,
            plugin_proposal_id=row.id, correlation_id=req.correlation_id,
        )  # fmt: skip
        raise BuilderError(409, "ai_refused", f"no generation: {blocked.value}",
                           ai_block=blocked.value, plugin_proposal_id=str(row.id))  # fmt: skip
    target = row
    if row.files is not None or row.stage != PluginStage.spec_ready.value:
        # Generated content is set once: a retry is a new revision of the same spec.
        rev = await ctx.db.scalar(
            select(func.max(BuilderPluginProposal.revision)).where(
                BuilderPluginProposal.requirement_id == row.requirement_id,
                BuilderPluginProposal.gap_key == row.gap_key,
            )
        )
        target = BuilderPluginProposal(
            id=uuid.uuid4(), requirement_id=row.requirement_id, owner_user_id=ctx.user_id,
            gap_key=row.gap_key, revision=int(rev or 0) + 1, parent_id=row.id, spec=row.spec,
            spec_sha256=row.spec_sha256, stage=PluginStage.spec_ready.value,
        )  # fmt: skip
        ctx.db.add(target)
        row.stage = PluginStage.superseded.value
        await ctx.db.flush()
    spec = CapabilitySpec.model_validate(target.spec)
    try:
        pkg = await generator.generate(
            ctx.db, ctx.ai, user_id=ctx.user_id, ai_mode=AiMode(req.ai_mode),
            requirement_id=req.id, plugin_proposal_id=target.id,
            correlation_id=req.correlation_id, spec=spec, settings=ctx.builder,
            now=datetime.now(UTC),
        )  # fmt: skip
    except generator.GenerationRefused as exc:
        if exc.code in AiBlock.__members__ and not exc.call_ids:
            await ctx.ai.record_block(
                ctx.db, user_id=ctx.user_id, purpose="capability_generation",
                reason=f"missing capability {target.gap_key}", block=AiBlock(exc.code),
                requirement_id=req.id, plugin_proposal_id=target.id,
                correlation_id=req.correlation_id,
            )  # fmt: skip
        # Nothing was generated: the proposal stays spec_ready; the refusal is recorded.
        raise BuilderError(409, "ai_refused", f"no generation: {exc.code}",
                           ai_block=exc.code, plugin_proposal_id=str(target.id),
                           call_ids=exc.call_ids) from None  # fmt: skip
    except generator.GenerationFailed as exc:
        target.stage = PluginStage.generation_failed.value
        target.error_code = exc.code[:64]
        await ctx.db.flush()
        await remember(ctx, key, "generate_plugin", d, "plugin_proposal", target.id)
        return target, True
    bundle = generator.package_bundle(pkg)
    target.files = pkg.files
    target.manifest = pkg.manifest
    target.bundle = bundle
    target.bundle_sha256 = pkg.bundle_sha256
    target.provenance = pkg.provenance.model_dump(mode="json")
    await ctx.db.flush()
    report = await _revalidate(ctx, target)
    assert report is not None
    target.static_report = report.model_dump(mode="json")
    target.stage = (PluginStage.static_passed if report.passed
                    else PluginStage.static_failed).value  # fmt: skip
    await ctx.db.flush()
    await remember(ctx, key, "generate_plugin", d, "plugin_proposal", target.id)
    return target, True


async def plugin_view(ctx: Ctx, row: BuilderPluginProposal) -> dict[str, Any]:
    """Stage derived (never trusted from the row), registry state, sandbox availability and
    the reasons nothing executes."""
    sb = await sandbox(ctx)
    version = None
    if row.registry_plugin_id and row.registry_version:
        version = await registry.get_version(ctx.db, row.registry_plugin_id,
                                             row.registry_version)  # fmt: skip
    stage = lifecycle.plugin_stage(row, version, sandbox_available=bool(sb["available"]))
    report = StaticReport.model_validate(row.static_report) if row.static_report else None
    pkg = package_of(row)
    verified = None
    if report is not None and pkg is not None:
        verified = sv.verify_report(report) and sv.report_matches(report, pkg)
    reasons: list[str] = ["generated code is never executed outside approved gVisor isolation"]
    if not sb["available"]:
        reasons.append(f"sandbox unavailable: {sb['reason']}")
    if report is not None:
        reasons.append("executable tests: blocked (sandbox_unavailable)")
        if not report.passed:
            reasons.append("static validation failed")
    if version is None and stage == PluginStage.static_passed:
        reasons.append("not registered: an admin registers it as a registry draft")
    if version is not None and version.lifecycle == "draft":
        reasons.append("registry draft: sandbox validation pending; activation blocked")
    return {
        "stage": stage,
        "static_report": report,
        "static_report_verified": verified,
        "registry_lifecycle": version.lifecycle if version is not None else None,
        "sandbox": sb,
        "blocked_reasons": reasons,
    }


async def register(ctx: Ctx, pid: uuid.UUID, *, key: str) -> tuple[BuilderPluginProposal, bool]:
    if not ctx.is_admin:
        raise BuilderError(403, "admin_required", "only an admin registers a generated plugin")
    row = await plugin_proposal(ctx, pid)
    d, prior = await replayed(ctx, key, "register_plugin", {"pid": str(pid)})
    if prior is not None:
        return await plugin_proposal(ctx, prior), False
    fresh = await _revalidate(ctx, row)

    def verify(report: StaticReport) -> bool:
        # The stored verdict must verify AND a fresh static run on the stored bytes must pass.
        return bool(sv.verify_report(report) and fresh is not None and fresh.passed
                    and fresh.digest == report.digest)  # fmt: skip

    try:
        await lifecycle.register_plugin_draft(
            ctx.db, row, actor=f"user:{ctx.user_id}", actor_user_id=ctx.user_id,
            client=ctx.client, settings=ctx.settings, is_admin=ctx.is_admin,
            verify_report=verify,
        )  # fmt: skip
    except lifecycle.LifecycleError as exc:
        raise BuilderError(exc.status, exc.code, exc.message) from None
    await remember(ctx, key, "register_plugin", d, "plugin_proposal", row.id)
    return row, True


# --------------------------------------------------------------------------- usage


async def usage(ctx: Ctx) -> dict[str, Any]:
    """Creation cost (this user's builder model calls) next to execution cost (the user's runs
    of workflows the builder published or reused). Unknown stays unknown."""
    from app.builder.ai import execution_usage

    creation = summarize_calls(
        (await ctx.db.execute(
            select(BuilderAiCall).where(BuilderAiCall.owner_user_id == ctx.user_id)
        )).scalars().all()
    )  # fmt: skip
    props = (
        (
            await ctx.db.execute(
                select(BuilderWorkflowProposal).where(
                    BuilderWorkflowProposal.owner_user_id == ctx.user_id,
                    BuilderWorkflowProposal.status.in_(["published", "valid"]),
                )
            )
        )
        .scalars()
        .all()
    )
    targets: dict[tuple[str, int], str] = {}
    for p in props:
        if p.published_workflow_id and p.published_version:
            targets[(p.published_workflow_id, p.published_version)] = "published"
        elif p.reused_workflow_id and p.reused_version:
            targets.setdefault((p.reused_workflow_id, p.reused_version), "reused")
    run_ids: list[uuid.UUID] = []
    listed: list[dict[str, Any]] = []
    for (wid, ver), how in sorted(targets.items()):
        runs = (
            (
                await ctx.db.execute(
                    select(OrchTask.id).where(
                        OrchTask.owner_user_id == ctx.user_id,
                        OrchTask.workflow_id == wid,
                        OrchTask.workflow_version == ver,
                    )
                )
            )
            .scalars()
            .all()
        )
        run_ids += list(runs)
        listed.append({"workflow_id": wid, "version": ver, "how": how, "runs": len(runs)})
    ex = await execution_usage(ctx.db, run_ids)
    execution: dict[str, Any] = {
        "calls": int(ex.get("calls", 0)),
        "blocked": 0,
        # ai.usage per run gives calls and cost; tokens are not summed there (unknown).
        "input_tokens": 0 if ex["calls"] == 0 else None,
        "output_tokens": 0 if ex["calls"] == 0 else None,
        "cost_usd": str(ex["cost_usd"]) if not ex["unknown_count"] else None,
        "unknown_cost_calls": int(ex["unknown_count"]),
        "by_purpose": {},
    }
    return {"creation": creation, "execution": execution, "published_workflows": listed,
            "runs_counted": len(run_ids)}  # fmt: skip
