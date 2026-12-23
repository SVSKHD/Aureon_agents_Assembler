"""/api/v1/workflows: immutable workflow versions and runs (Phase 2, minimal; Phase 3 adds the
compiler). Signed-in users read definitions and start runs of their own (CSRF + Idempotency-Key,
like orchestrator tasks); creating a version is admin + CSRF and audited. A run is an ordinary
orch task executed by the existing orchestrator worker.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.ui import ui_meta, ui_module
from app.auth.deps import AdminRequired, CsrfProtected, Current, DbSession
from app.models.orch import OrchWorkflow, OrchWorkflowVersion
from app.orchestrator.scopes import scopes_for_role
from app.orchestrator.task_store import TaskError
from app.plugins import workflows
from app.plugins.workflows import WorkflowDefinition
from app.schemas.common import Page
from app.schemas.plugins import (
    RunStartIn,
    RunStartOut,
    WorkflowDetailOut,
    WorkflowSummaryOut,
    WorkflowVersionBrief,
    WorkflowVersionOut,
)
from app.services import audit
from app.services.audit import ClientInfo
from app.workflows.definition import WorkflowDefinitionV2

UI_MODULE = ui_module("workflows", label="Workflows", group="platform", icon="workflow", order=61)
router = APIRouter(prefix="/v1/workflows", tags=["workflows"])


def _http(exc: TaskError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "detail": exc.message})


def _version_out(v: OrchWorkflowVersion, *, created: bool = False) -> WorkflowVersionOut:
    return WorkflowVersionOut(
        workflow_id=v.workflow_id,
        version=v.version,
        sha256=v.sha256,
        created_by=v.created_by,
        created_at=v.created_at,
        created=created,
        definition=workflows.parse_definition(v.definition),
        schema_version=v.schema_version,
        plan_sha256=v.plan_sha256,
    )


def _brief(v: OrchWorkflowVersion) -> WorkflowVersionBrief:
    return WorkflowVersionBrief(
        version=v.version,
        sha256=v.sha256,
        steps=len((v.definition or {}).get("steps") or []),
        created_by=v.created_by,
        created_at=v.created_at,
    )


async def _versions(db: DbSession, workflow_id: str) -> list[OrchWorkflowVersion]:
    return list(
        await db.scalars(
            select(OrchWorkflowVersion)
            .where(OrchWorkflowVersion.workflow_id == workflow_id)
            .order_by(OrchWorkflowVersion.version.desc())
        )
    )


def _wf_out(w: OrchWorkflow, count: int, latest: int | None) -> WorkflowSummaryOut:
    return WorkflowSummaryOut(
        id=w.id,
        title=w.title,
        description=w.description,
        created_by=w.created_by,
        created_at=w.created_at,
        version_count=count,
        latest_version=latest,
    )


@router.get("", response_model=Page[WorkflowSummaryOut])
async def list_workflows(
    _: Current,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[WorkflowSummaryOut]:
    total = await db.scalar(select(func.count()).select_from(OrchWorkflow))
    stats = (
        select(
            OrchWorkflowVersion.workflow_id.label("wid"),
            func.count().label("n"),
            func.max(OrchWorkflowVersion.version).label("latest"),
        )
        .group_by(OrchWorkflowVersion.workflow_id)
        .subquery()
    )
    rows = (
        await db.execute(
            select(OrchWorkflow, stats.c.n, stats.c.latest)
            .outerjoin(stats, stats.c.wid == OrchWorkflow.id)
            .order_by(OrchWorkflow.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return Page(
        items=[_wf_out(w, int(n or 0), latest) for w, n, latest in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


async def _workflow_or_404(db: DbSession, workflow_id: str) -> OrchWorkflow:
    w = await db.get(OrchWorkflow, workflow_id)
    if w is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found"})
    return w


@router.get("/{workflow_id}", response_model=WorkflowDetailOut)
async def get_workflow(workflow_id: str, _: Current, db: DbSession) -> WorkflowDetailOut:
    w = await _workflow_or_404(db, workflow_id)
    versions = await _versions(db, workflow_id)
    base = _wf_out(w, len(versions), versions[0].version if versions else None)
    return WorkflowDetailOut(**base.model_dump(), versions=[_brief(v) for v in versions])


@router.get("/{workflow_id}/versions", response_model=list[WorkflowVersionBrief])
async def list_workflow_versions(
    workflow_id: str, _: Current, db: DbSession
) -> list[WorkflowVersionBrief]:
    await _workflow_or_404(db, workflow_id)
    return [_brief(v) for v in await _versions(db, workflow_id)]


@router.get("/{workflow_id}/versions/{version}", response_model=WorkflowVersionOut)
async def get_workflow_version(
    workflow_id: str, version: int, _: Current, db: DbSession
) -> WorkflowVersionOut:
    v = await workflows.get_version(db, workflow_id, version)
    if v is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found"})
    return _version_out(v)


@router.post(
    "/{workflow_id}/versions",
    response_model=WorkflowVersionOut,
    openapi_extra=ui_meta(label="Publish workflow version", kind="form", danger="confirm"),
)
async def create_workflow_version(
    workflow_id: str,
    body: WorkflowDefinition | WorkflowDefinitionV2,
    request: Request,
    response: Response,
    admin: AdminRequired,
    db: DbSession,
) -> WorkflowVersionOut:
    """Publish an immutable version (201). An identical definition returns the existing
    version (200). Every plugin must be pinned exactly and active. A body with
    `schema_version: 2` is a graph definition (Phase 3): it is compiled, and a graph that
    cannot run (cycle, bad ref, unbounded foreach, ...) is refused before any run exists."""
    if body.id != workflow_id:
        raise HTTPException(422, {"code": "id_mismatch", "detail": "body id must match the path"})
    settings = request.app.state.settings
    try:
        row, created = await workflows.create_version(
            db, body, actor=f"user:{admin.user.id}", settings=settings
        )
    except TaskError as exc:
        await db.rollback()
        raise _http(exc) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, {"code": "version_conflict"}) from exc
    if created:
        audit.record(
            db,
            "workflow_version_created",
            ClientInfo.from_request(request),
            actor_user_id=admin.user.id,
            details={"workflow": f"{row.workflow_id}@{row.version}", "sha256": row.sha256},
        )
    await db.commit()
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return _version_out(row, created=created)


@router.post(
    "/{workflow_id}/versions/{version}/runs",
    response_model=RunStartOut,
    openapi_extra=ui_meta(label="Run workflow", kind="form", danger="confirm"),
)
async def start_workflow_run(
    workflow_id: str,
    version: int,
    body: RunStartIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> RunStartOut:
    """Start a run owned by the caller (201); the same key and body returns it again (200)."""
    settings = request.app.state.settings
    # Read before any rollback below expires the ORM objects.
    owner_id = current.user.id
    scopes = scopes_for_role(current.user.role.name)
    row = await workflows.get_version(db, workflow_id, version)
    if row is not None and row.schema_version != 2:
        bad = sorted(k for k, v in body.inputs.items() if not isinstance(v, dict))
        if bad:  # v1: {step_key: {input: value}}
            raise HTTPException(
                422, {"code": "invalid_inputs", "detail": f"not an object: {', '.join(bad)}"[:200]}
            )

    async def start() -> workflows.RunStart:
        return await workflows.start_run(
            db,
            workflow_id,
            version,
            owner_user_id=owner_id,
            scopes=scopes,
            settings=settings,
            idempotency_key=idempotency_key,
            inputs=body.inputs,
        )

    try:
        try:
            started = await start()
        except IntegrityError:
            # A concurrent start with the same key won the unique (owner, key) race. Read it
            # back: the same request digest returns that run (200), another one is a 409.
            await db.rollback()
            started = await start()
    except TaskError as exc:
        await db.rollback()
        raise _http(exc) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            409,
            {
                "code": "idempotency_conflict",
                "detail": "this Idempotency-Key is being used by another request; retry",
            },
        ) from exc
    task = started.task
    if started.created:
        audit.record(
            db,
            "workflow_run_started",
            ClientInfo.from_request(request),
            actor_user_id=owner_id,
            details={"task_id": str(task.id), "workflow": f"{workflow_id}@{version}"},
        )
    await db.commit()
    response.status_code = status.HTTP_201_CREATED if started.created else status.HTTP_200_OK
    return RunStartOut(
        run_id=task.id,
        title=task.title,
        status=task.status,
        workflow_id=workflow_id,
        workflow_version=version,
        correlation_id=task.correlation_id,
        created=started.created,
        created_at=task.created_at,
    )
