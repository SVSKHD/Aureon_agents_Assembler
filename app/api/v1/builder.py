"""Phase 4 Agent Builder (docs/platform/PHASE_4_ARCHITECTURE.md 1.5). Prefix /api/v1/builder.

Session cookie on every route; CSRF and an Idempotency-Key on every write. Every row is the
caller's own: another account's id is 404, admins included. `BUILDER_ENABLED=false` answers
503 `builder_disabled` on every route but /status. Errors are {"detail": {"code", "message"}}.

AI designs, Python executes, humans control: routine routes never call a model. Only
`POST /requirements/{id}/proposals` with mode=ai and `POST /plugin-proposals/{id}/generate`
may, and only when the requirement allowed AI and every gate passes. Generated code is never
executed: activation needs approved gVisor isolation, which is not available. Runs of a
published workflow use the existing execution API (/api/v1/workflows, /api/v1/runtime).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response

from app.api.ui import ui_meta, ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.builder import service as svc
from app.builder.ai import BuilderAi
from app.builder.contracts import AiMode, CompileReport, Resolution
from app.builder.settings import BuilderSettings, builder_settings
from app.models.auth import ROLE_ADMIN
from app.models.builder import BuilderAiCall, BuilderPluginProposal, BuilderWorkflowProposal
from app.schemas import builder as s
from app.schemas.common import Page
from app.services.approvals import ApprovalGate
from app.services.audit import ClientInfo

UI_MODULE = ui_module("builder", label="Agent Builder", group="platform", icon="sparkles", order=64)
router = APIRouter(prefix="/v1/builder", tags=["builder"])

IdemKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]
GapKey = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
ERRORS: dict[int | str, dict[str, Any]] = {404: {}, 409: {}, 422: {}, 503: {}}


def get_builder_settings() -> BuilderSettings:
    return builder_settings()


BuilderSettingsDep = Annotated[BuilderSettings, Depends(get_builder_settings)]


def _ai(request: Request) -> Any:
    """The builder AI interface; tests replace it through app.state.builder_ai."""
    override = getattr(request.app.state, "builder_ai", None)
    if override is not None:
        return override
    return BuilderAi.from_app_state(request.app.state)


def _ctx(request: Request, current: Any, db: Any, bs: BuilderSettings, *, write: bool) -> svc.Ctx:
    if not bs.BUILDER_ENABLED:
        raise HTTPException(
            503, {"code": "builder_disabled", "message": "the Agent Builder is not enabled"}
        )
    del write
    return svc.Ctx(
        db=db,
        user=current.user,
        is_admin=current.user.role.name == ROLE_ADMIN,
        settings=request.app.state.settings,
        builder=bs,
        ai=_ai(request),
        app_state=request.app.state,
        client=ClientInfo.from_request(request),
    )


def _http(exc: svc.BuilderError) -> HTTPException:
    return HTTPException(exc.status, exc.detail())


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


# --------------------------------------------------------------------------- views


def _call_out(r: BuilderAiCall) -> s.BuilderAiCallOut:
    return s.BuilderAiCallOut(
        id=r.id,
        at=r.at,
        purpose=r.purpose,
        reason=r.reason,
        provider=r.provider,
        model_requested=r.model_requested,
        model_actual=r.model_actual,
        attempt=r.attempt,
        retry_count=r.retry_count,
        result=r.result,
        error_code=r.error_code,
        duration_ms=r.duration_ms,
        input_tokens=r.input_tokens,
        output_tokens=r.output_tokens,
        cost_usd=None if (r.cost_usd is None or not r.cost_known) else str(r.cost_usd),
        usage_id=r.usage_id,
        workflow_proposal_id=r.workflow_proposal_id,
        plugin_proposal_id=r.plugin_proposal_id,
    )


def _graph(definition: dict[str, Any], report: CompileReport) -> tuple[list[Any], list[Any]]:
    level = {k: i for i, keys in enumerate(report.levels) for k in keys}
    blocked = set(report.blocked_steps)
    raw = definition.get("steps")
    steps: list[Any] = raw if isinstance(raw, list) else []
    nodes, edges = [], []
    prev: str | None = None
    v2 = int(definition.get("schema_version", 1) or 1) == 2
    for i, st in enumerate(steps):
        if not isinstance(st, dict):
            continue
        key = str(st.get("key", i))
        deps = [str(d) for d in (st.get("depends_on") or [])] if v2 else ([prev] if prev else [])
        nodes.append(
            s.BuilderGraphNodeOut(
                key=key,
                name=str(st.get("name") or key),
                plugin=str(st.get("plugin", "")),
                level=level.get(key, i),
                depends_on=deps,
                has_condition=bool(st.get("when")),
                foreach=bool(st.get("foreach")),
                blocked=key in blocked,
            )
        )
        edges += [{"from": d, "to": key} for d in deps]
        prev = key
    return nodes, edges


async def _proposal_out(
    ctx: svc.Ctx, p: BuilderWorkflowProposal, *, created: bool = True
) -> s.BuilderProposalOut:
    report = CompileReport.model_validate(p.compile)
    nodes, edges = _graph(p.definition, report)
    calls = await svc.ai_calls(ctx, workflow_proposal_id=p.id)
    return s.BuilderProposalOut(
        id=p.id,
        requirement_id=p.requirement_id,
        revision=p.revision,
        parent_id=p.parent_id,
        origin=p.origin,
        status=p.status,
        definition=p.definition,
        definition_sha256=p.definition_sha256,
        compile=report,
        nodes=nodes,
        edges=edges,
        reused_workflow_id=p.reused_workflow_id,
        reused_version=p.reused_version,
        approval_request_id=p.approval_request_id,
        approval_status=await svc.approval_status(ctx, p.approval_request_id),
        published_workflow_id=p.published_workflow_id,
        published_version=p.published_version,
        note=p.note,
        ai_calls=[_call_out(c) for c in calls],
        created_at=p.created_at,
        created=created,
    )


async def _plugin_out(
    ctx: svc.Ctx, p: BuilderPluginProposal, *, created: bool = True
) -> s.BuilderPluginProposalOut:
    view = await svc.plugin_view(ctx, p)
    calls = await svc.ai_calls(ctx, plugin_proposal_id=p.id)
    return s.BuilderPluginProposalOut(
        id=p.id,
        requirement_id=p.requirement_id,
        gap_key=p.gap_key,
        revision=p.revision,
        stage=view["stage"],
        error_code=p.error_code,
        spec=p.spec,
        spec_sha256=p.spec_sha256,
        files=p.files,
        manifest=p.manifest,
        bundle_sha256=p.bundle_sha256,
        bundle_bytes=len(p.bundle) if p.bundle is not None else None,
        provenance=p.provenance,
        static_report=view["static_report"],
        static_report_verified=view["static_report_verified"],
        registry_plugin_id=p.registry_plugin_id,
        registry_version=p.registry_version,
        registry_lifecycle=view["registry_lifecycle"],
        sandbox=view["sandbox"],
        blocked_reasons=view["blocked_reasons"],
        ai_calls=[_call_out(c) for c in calls],
        created_at=p.created_at,
        created=created,
    )


async def _requirement_out(
    ctx: svc.Ctx, r: Any, *, created: bool = True
) -> s.BuilderRequirementOut:
    props = await svc.proposals_of(ctx, r.id)
    plugs = await svc.plugin_proposals_of(ctx, r.id)
    calls = await svc.ai_calls(ctx, requirement_id=r.id)
    return s.BuilderRequirementOut(
        id=r.id,
        text=r.text,
        ai_mode=r.ai_mode,
        outcome=r.outcome,
        requirement_key=r.requirement_key,
        created_at=r.created_at,
        params=r.params,
        correlation_id=r.correlation_id,
        resolution=Resolution.model_validate(r.resolution),
        proposals=[
            s.BuilderProposalBrief(
                id=p.id,
                revision=p.revision,
                origin=p.origin,
                status=p.status,
                published_workflow_id=p.published_workflow_id,
                published_version=p.published_version,
                created_at=p.created_at,
            )
            for p in props
        ],
        plugin_proposals=[
            s.BuilderPluginProposalBrief(
                id=p.id,
                gap_key=p.gap_key,
                revision=p.revision,
                plugin_id=str((p.spec or {}).get("plugin_id", "")),
                stage=(await svc.plugin_view(ctx, p))["stage"],
                created_at=p.created_at,
            )
            for p in plugs
        ],
        ai_usage=s.BuilderAiUsageSummaryOut(**svc.summarize_calls(calls)),
        created=created,
    )


# --------------------------------------------------------------------------- routes


@router.get(
    "/status",
    response_model=s.BuilderStatusOut,
    openapi_extra=ui_meta(label="Builder status", kind="detail"),
)
async def get_status(
    request: Request, current: Current, db: DbSession, bs: BuilderSettingsDep
) -> s.BuilderStatusOut:
    """Flags, whether a builder model call would be made for you now (and why not), budget,
    sandbox availability. Never calls a model."""
    ctx = svc.Ctx(
        db=db,
        user=current.user,
        is_admin=current.user.role.name == ROLE_ADMIN,
        settings=request.app.state.settings,
        builder=bs,
        ai=_ai(request),
        app_state=request.app.state,
        client=ClientInfo.from_request(request),
    )
    return s.BuilderStatusOut(**await svc.status(ctx))


@router.get(
    "/capabilities",
    response_model=s.BuilderCapabilitySearchOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Discover capabilities", kind="detail"),
)
async def discover(
    request: Request,
    current: Current,
    db: DbSession,
    bs: BuilderSettingsDep,
    q: Annotated[str, Query(min_length=1, max_length=4000)],
) -> s.BuilderCapabilitySearchOut:
    """Deterministic discovery for a text (no persistence, no model call)."""
    ctx = _ctx(request, current, db, bs, write=False)
    res = await svc.resolve_text(ctx, q, {}, AiMode.off)
    return s.BuilderCapabilitySearchOut(resolution=res)


@router.post(
    "/requirements",
    response_model=s.BuilderRequirementOut,
    status_code=201,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Describe a requirement", kind="form", danger="confirm"),
)
async def create_requirement(
    body: s.BuilderRequirementIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderRequirementOut:
    """Resolve a requirement deterministically: reuse, parameters, composition, gaps,
    ambiguity, and whether AI would be needed and why. No model call."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    try:
        row, created = await svc.create_requirement(
            ctx, text=body.text, params=body.params, ai_mode=body.ai_mode, key=idempotency_key
        )
        out = await _requirement_out(ctx, row, created=created)
        await db.commit()
    except svc.BuilderError as exc:
        await db.rollback()
        raise _http(exc) from None
    if not created:
        response.status_code = 200
    return out


@router.get(
    "/requirements",
    response_model=Page[s.BuilderRequirementSummaryOut],
    responses=ERRORS,
    openapi_extra=ui_meta(label="Requirement history", kind="list"),
)
async def list_requirements(
    request: Request,
    current: Current,
    db: DbSession,
    bs: BuilderSettingsDep,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[s.BuilderRequirementSummaryOut]:
    ctx = _ctx(request, current, db, bs, write=False)
    rows, total = await svc.list_requirements(ctx, limit=limit, offset=offset)
    items = [
        s.BuilderRequirementSummaryOut(
            id=r.id,
            text=r.text,
            ai_mode=r.ai_mode,
            outcome=r.outcome,
            requirement_key=r.requirement_key,
            created_at=r.created_at,
        )
        for r in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/requirements/{requirement_id}",
    response_model=s.BuilderRequirementOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Requirement", kind="detail"),
)
async def get_requirement(
    requirement_id: uuid.UUID,
    request: Request,
    current: Current,
    db: DbSession,
    bs: BuilderSettingsDep,
) -> s.BuilderRequirementOut:
    ctx = _ctx(request, current, db, bs, write=False)
    try:
        return await _requirement_out(ctx, await svc.requirement(ctx, requirement_id))
    except svc.BuilderError as exc:
        raise _http(exc) from None


@router.post(
    "/requirements/{requirement_id}/proposals",
    response_model=s.BuilderProposalOut,
    status_code=201,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Propose a workflow", kind="action", danger="confirm"),
)
async def create_proposal(
    requirement_id: uuid.UUID,
    body: s.BuilderProposalCreateIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderProposalOut:
    """mode=reuse (an approved workflow, 0 AI), compose (deterministic recipe, 0 AI) or ai
    (only when the resolution needs AI and it is allowed; validated by the compiler)."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    try:
        row, created = await svc.create_proposal(
            ctx,
            requirement_id,
            mode=body.mode,
            workflow_id=body.workflow_id,
            workflow_version=body.workflow_version,
            params=body.params,
            key=idempotency_key,
        )
        out = await _proposal_out(ctx, row, created=created)
        await db.commit()
    except svc.BuilderError as exc:
        # A blocked model call is still recorded (builder.ai_calls): keep that row.
        if exc.code == "ai_refused" or exc.code == "design_failed":
            await db.commit()
        else:
            await db.rollback()
        raise _http(exc) from None
    if not created:
        response.status_code = 200
    return out


@router.get(
    "/proposals/{proposal_id}",
    response_model=s.BuilderProposalOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Workflow proposal", kind="detail"),
)
async def get_proposal(
    proposal_id: uuid.UUID,
    request: Request,
    current: Current,
    db: DbSession,
    bs: BuilderSettingsDep,
) -> s.BuilderProposalOut:
    ctx = _ctx(request, current, db, bs, write=False)
    try:
        return await _proposal_out(ctx, await svc.proposal(ctx, proposal_id))
    except svc.BuilderError as exc:
        raise _http(exc) from None


@router.post(
    "/proposals/{proposal_id}/revisions",
    response_model=s.BuilderProposalOut,
    status_code=201,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Edit proposal", kind="form", danger="confirm"),
)
async def revise_proposal(
    proposal_id: uuid.UUID,
    body: s.BuilderProposalRevisionIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderProposalOut:
    """A user edit becomes a new immutable revision, validated deterministically."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    try:
        row, created = await svc.revise_proposal(
            ctx,
            proposal_id,
            definition=body.definition,
            patch=body.patch,
            note=body.note,
            key=idempotency_key,
        )
        out = await _proposal_out(ctx, row, created=created)
        await db.commit()
    except svc.BuilderError as exc:
        await db.rollback()
        raise _http(exc) from None
    if not created:
        response.status_code = 200
    return out


@router.post(
    "/proposals/{proposal_id}/submit",
    response_model=s.BuilderSubmitOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Request approval", kind="action", danger="approval"),
)
async def submit_proposal(
    proposal_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderSubmitOut:
    """File a `builder.workflow` approval bound to the exact definition, plan, pins,
    permissions and side effects. Another admin approves it on /api/v1/approvals."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    gate = ApprovalGate(request.app.state.sessionmaker, request.app.state.settings)
    try:
        row, approval, _created = await svc.submit(ctx, proposal_id, key=idempotency_key, gate=gate)
        out = s.BuilderSubmitOut(
            proposal_id=row.id,
            status=row.status,
            approval_request_id=approval.id,
            approval_status=approval.status,
            workflow_id_to_publish=str((approval.payload or {}).get("workflow_id_to_publish")),
        )
        await db.commit()
    except svc.BuilderError as exc:
        await db.rollback()
        raise _http(exc) from None
    return out


@router.post(
    "/requirements/{requirement_id}/gaps/{gap_key}/spec",
    response_model=s.BuilderPluginProposalOut,
    status_code=201,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Specify missing capability", kind="form", danger="confirm"),
)
async def create_spec(
    requirement_id: uuid.UUID,
    gap_key: GapKey,
    body: s.BuilderSpecIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderPluginProposalOut:
    """The deterministic CapabilitySpec of a gap (schemas, limits, no permissions,
    acceptance criteria, examples, what was searched) before any generation."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    try:
        row, created = await svc.create_spec(
            ctx, requirement_id, gap_key, overrides=body.overrides, key=idempotency_key
        )
        out = await _plugin_out(ctx, row, created=created)
        await db.commit()
    except svc.BuilderError as exc:
        await db.rollback()
        raise _http(exc) from None
    if not created:
        response.status_code = 200
    return out


@router.post(
    "/plugin-proposals/{plugin_proposal_id}/generate",
    response_model=s.BuilderPluginProposalOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Generate plugin draft", kind="action", danger="confirm"),
)
async def generate(
    plugin_proposal_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderPluginProposalOut:
    """AI writes code for the spec (when allowed); the server builds the manifest and runs
    static validation. Nothing is imported or executed; executable tests stay blocked."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    try:
        row, _created = await svc.generate(ctx, plugin_proposal_id, key=idempotency_key)
        out = await _plugin_out(ctx, row)
        await db.commit()
    except svc.BuilderError as exc:
        if exc.code == "ai_refused":  # keep the recorded refusal (builder.ai_calls)
            await db.commit()
        else:
            await db.rollback()
        raise _http(exc) from None
    return out


@router.get(
    "/plugin-proposals/{plugin_proposal_id}",
    response_model=s.BuilderPluginProposalOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="Generated plugin", kind="detail"),
)
async def get_plugin_proposal(
    plugin_proposal_id: uuid.UUID,
    request: Request,
    current: Current,
    db: DbSession,
    bs: BuilderSettingsDep,
) -> s.BuilderPluginProposalOut:
    ctx = _ctx(request, current, db, bs, write=False)
    try:
        return await _plugin_out(ctx, await svc.plugin_proposal(ctx, plugin_proposal_id))
    except svc.BuilderError as exc:
        raise _http(exc) from None


@router.post(
    "/plugin-proposals/{plugin_proposal_id}/register",
    response_model=s.BuilderPluginProposalOut,
    responses={**ERRORS, 403: {}},
    openapi_extra=ui_meta(
        label="Register as draft", kind="action", danger="confirm", roles=["admin"]
    ),
)
async def register(
    plugin_proposal_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    bs: BuilderSettingsDep,
    idempotency_key: IdemKey,
) -> s.BuilderPluginProposalOut:
    """Admins only: import a statically validated package as an untrusted registry draft
    (stage sandbox_validation_pending). Activation stays blocked without sandbox evidence."""
    _no_store(response)
    ctx = _ctx(request, current, db, bs, write=True)
    try:
        row, _created = await svc.register(ctx, plugin_proposal_id, key=idempotency_key)
        out = await _plugin_out(ctx, row)
        await db.commit()
    except svc.BuilderError as exc:
        await db.rollback()
        raise _http(exc) from None
    return out


@router.get(
    "/usage",
    response_model=s.BuilderUsageOut,
    responses=ERRORS,
    openapi_extra=ui_meta(label="AI usage", kind="detail"),
)
async def get_usage(
    request: Request, current: Current, db: DbSession, bs: BuilderSettingsDep
) -> s.BuilderUsageOut:
    """One-time creation cost (builder model calls) vs execution cost of the runs of your
    builder workflows (0 for Python-only runs)."""
    ctx = _ctx(request, current, db, bs, write=False)
    return s.BuilderUsageOut(**await svc.usage(ctx))


__all__ = ["UI_MODULE", "router"]
