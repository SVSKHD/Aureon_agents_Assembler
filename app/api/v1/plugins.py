"""/api/v1/plugins: the shared capability registry (Phase 2, docs/platform/PLUGIN_REGISTRY.md).

Signed-in users read the catalogue, discovery and usage (usage is owner-scoped; admins see all).
Lifecycle transitions are admin + CSRF and audited (`plugin_lifecycle_<to>`). Responses never
carry handler source, file paths or secret values; `source_ref` is shown to admins only.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select

from app.api.ui import ui_meta, ui_module
from app.auth.deps import AdminRequired, Current, DbSession
from app.models.plugins import Plugin, PluginVersion
from app.plugins import discovery, metrics, registry, workflows
from app.plugins.contract import EXECUTABLE_STATES, Lifecycle
from app.plugins.redact import strip_abs_paths
from app.schemas.common import Page
from app.schemas.plugins import (
    DependencyOut,
    DiscoveryMatchOut,
    ExecutionContractOut,
    LifecycleIn,
    LifecycleStateOut,
    PluginDetailOut,
    PluginOut,
    PluginUsageOut,
    PluginVersionBrief,
    PluginVersionDetailOut,
    ProvenanceOut,
    SecurityOut,
    WorkflowRefOut,
)
from app.services.audit import ClientInfo

UI_MODULE = ui_module("plugins", label="Plugins", group="platform", icon="puzzle", order=60)
router = APIRouter(prefix="/v1/plugins", tags=["plugins"])


def _is_admin(current: Current) -> bool:
    return bool(current.user.role.name == "admin")


def _err(exc: registry.RegistryError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "detail": exc.message})


def _brief(v: PluginVersion) -> PluginVersionBrief:
    return PluginVersionBrief(
        version=v.version,
        lifecycle=v.lifecycle,
        checksum=v.checksum,
        execution_mode=v.execution_mode,
        side_effect=v.side_effect,
        determinism=v.determinism,
        trust=v.trust,
        created_at=v.created_at,
    )


def _plugin_out(p: Plugin, versions: list[PluginVersion]) -> PluginOut:
    return PluginOut(
        id=p.id,
        name=p.name,
        description=p.description,
        category=p.category,
        capabilities=sorted(p.capabilities or []),
        tags=sorted(p.tags or []),
        author=p.author,
        creation_method=p.creation_method,
        version_count=len(versions),
        latest_active_version=registry.latest_active(versions),
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


@router.get("", response_model=Page[PluginOut])
async def list_plugins(
    _: Current,
    db: DbSession,
    capability: Annotated[str | None, Query(max_length=80)] = None,
    category: Annotated[str | None, Query(max_length=24)] = None,
    lifecycle: Lifecycle | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[PluginOut]:
    """Plugins with at least one version matching the filters, by id."""
    conds = []
    if category:
        conds.append(Plugin.category == category)
    if lifecycle is not None:
        conds.append(
            Plugin.id.in_(
                select(PluginVersion.plugin_id).where(PluginVersion.lifecycle == lifecycle.value)
            )
        )
    # The catalogue is small; the capability rule (exact or dot-boundary prefix) is the same
    # function discovery uses, applied in Python so both always agree.
    plugins = [
        p
        for p in await db.scalars(select(Plugin).where(*conds).order_by(Plugin.id))
        if not capability or discovery.capability_match(p.capabilities or [], capability)[0]
    ]
    total = len(plugins)
    plugins = plugins[offset : offset + limit]
    ids = [p.id for p in plugins]
    versions: dict[str, list[PluginVersion]] = {i: [] for i in ids}
    if ids:
        for v in await db.scalars(select(PluginVersion).where(PluginVersion.plugin_id.in_(ids))):
            versions[v.plugin_id].append(v)
    return Page(
        items=[_plugin_out(p, versions[p.id]) for p in plugins],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/discover", response_model=list[DiscoveryMatchOut])
async def discover_plugins(
    current: Current,
    db: DbSession,
    capability: Annotated[str | None, Query(max_length=80)] = None,
    category: Annotated[str | None, Query(max_length=24)] = None,
    accepts_schema_of: Annotated[
        str | None, Query(max_length=140, description="a plugin ref id@x.y.z")
    ] = None,
    permission: Annotated[
        list[str] | None,
        Query(max_length=16, description="scopes available; defaults to the caller's role"),
    ] = None,
    side_effect: Annotated[str | None, Query(max_length=16)] = None,
    determinism: Annotated[str | None, Query(max_length=16)] = None,
    include_inactive: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DiscoveryMatchOut]:
    """Deterministic discovery (no AI): see app/plugins/discovery.py for the rules."""
    from app.orchestrator.scopes import scopes_for_role

    accepts = None
    if accepts_schema_of:
        try:
            pid, ver = registry.parse_ref(accepts_schema_of)
        except registry.RegistryError as exc:
            raise _err(exc) from exc
        producer = await registry.get_version(db, pid, ver)
        if producer is None:
            raise HTTPException(404, {"code": "not_found", "detail": "no such plugin version"})
        accepts = producer.output_schema
    scopes = (
        frozenset(permission) if permission is not None else scopes_for_role(current.user.role.name)
    )
    q = discovery.Query(
        capability=capability,
        category=category,
        lifecycles=(
            frozenset(s.value for s in Lifecycle)
            if include_inactive
            else frozenset(s.value for s in EXECUTABLE_STATES)
        ),
        permissions=scopes,
        side_effect=side_effect,
        determinism=determinism,
        accepts=accepts,
    )
    # Reuse (shown and used for ordering) counts the caller's own runs; admins see everyone's.
    matches = await discovery.discover(
        db, q, user_id=None if _is_admin(current) else current.user.id
    )
    return [
        DiscoveryMatchOut(
            plugin_id=m.candidate.plugin_id,
            version=m.candidate.version,
            name=m.candidate.name,
            category=m.candidate.category,
            capabilities=list(m.candidate.capabilities),
            lifecycle=m.candidate.lifecycle,
            side_effect=m.candidate.side_effect,
            determinism=m.candidate.determinism,
            exact_capability=m.exact_capability,
            score=m.score,
            matched_properties=list(m.matched),
            reuse_runs=m.candidate.reuse,
        )
        for m in matches[:limit]
    ]


def _usage_out(u: metrics.PluginUsage) -> PluginUsageOut:
    return PluginUsageOut(**u.__dict__)


@router.get("/usage", response_model=list[PluginUsageOut])
async def plugin_usage(
    current: Current,
    db: DbSession,
    plugin_id: Annotated[str | None, Query(max_length=100)] = None,
) -> list[PluginUsageOut]:
    """Per-version executions, reuse and durations from plugins.executions (own rows; admin:
    everyone's)."""
    scope = metrics.Scope(
        user_id=None if _is_admin(current) else current.user.id, plugin_id=plugin_id
    )
    return [_usage_out(u) for u in await metrics.per_plugin(db, scope)]


async def _plugin_or_404(db: DbSession, plugin_id: str) -> Plugin:
    p = await db.get(Plugin, plugin_id)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found"})
    return p


@router.get("/{plugin_id}", response_model=PluginDetailOut)
async def get_plugin(plugin_id: str, _: Current, db: DbSession) -> PluginDetailOut:
    p = await _plugin_or_404(db, plugin_id)
    versions = await registry.list_versions(db, plugin_id)
    base = _plugin_out(p, versions)
    return PluginDetailOut(**base.model_dump(), versions=[_brief(v) for v in versions])


@router.get("/{plugin_id}/versions", response_model=list[PluginVersionBrief])
async def list_plugin_versions(
    plugin_id: str, _: Current, db: DbSession
) -> list[PluginVersionBrief]:
    await _plugin_or_404(db, plugin_id)
    return [_brief(v) for v in await registry.list_versions(db, plugin_id)]


async def _version_detail(
    db: DbSession, p: Plugin, v: PluginVersion, *, admin: bool
) -> PluginVersionDetailOut:
    compat = await workflows.compatible_workflow_versions(db, v.plugin_id, v.version)
    return PluginVersionDetailOut(
        plugin_id=v.plugin_id,
        version=v.version,
        name=p.name,
        description=p.description,
        category=p.category,
        capabilities=sorted(p.capabilities or []),
        input_schema=v.input_schema,
        output_schema=v.output_schema,
        config_schema=v.config_schema,
        contract=ExecutionContractOut(
            determinism=v.determinism,
            idempotent=v.idempotent,
            retry_eligible=v.retry_eligible,
            side_effect=v.side_effect,
            execution_mode=v.execution_mode,
            timeout_seconds=v.timeout_seconds,
            limits={k: int(x) for k, x in (v.limits or {}).items()},
            ai_usage=v.ai_usage,
            replaces_ai_purpose=v.replaces_ai_purpose,
        ),
        security=SecurityOut(
            permissions=list(v.permissions or []),
            network=v.network,
            filesystem=v.filesystem,
            secret_refs=list(v.secret_refs or []),
            approval_required=v.approval_required,
            trust=v.trust,
        ),
        provenance=ProvenanceOut(
            creation_method=v.creation_method,
            author=p.author,
            checksum=v.checksum,
            wraps=v.wraps,
            source_ref=v.source_ref if admin else None,
            test_refs=list(v.test_refs or []),
        ),
        dependencies=[
            DependencyOut(distribution=str(d[0]), spec=str(d[1]) if len(d) > 1 else "")
            for d in (v.dependencies or [])
            if isinstance(d, list) and d
        ],
        lifecycle=LifecycleStateOut(
            state=v.lifecycle,
            changed_at=v.lifecycle_changed_at,
            changed_by=v.lifecycle_changed_by if admin else None,
            reason=v.lifecycle_reason,
            executable=Lifecycle(v.lifecycle) in EXECUTABLE_STATES,
        ),
        test_evidence=strip_abs_paths(v.test_evidence or {}),
        compatible_workflow_versions=[WorkflowRefOut(workflow_id=w, version=n) for w, n in compat],
        created_at=v.created_at,
    )


@router.get("/{plugin_id}/versions/{version}", response_model=PluginVersionDetailOut)
async def get_plugin_version(
    plugin_id: str, version: str, current: Current, db: DbSession
) -> PluginVersionDetailOut:
    """One immutable version: schemas, contract, security, provenance, test evidence,
    lifecycle and the workflow versions that pin it. Revoked versions stay readable."""
    p = await _plugin_or_404(db, plugin_id)
    v = await registry.get_version(db, plugin_id, version)
    if v is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found"})
    return await _version_detail(db, p, v, admin=_is_admin(current))


@router.post(
    "/{plugin_id}/versions/{version}/lifecycle",
    response_model=PluginVersionDetailOut,
    openapi_extra=ui_meta(label="Change lifecycle", kind="form", danger="approval"),
)
async def transition_plugin_version(
    plugin_id: str,
    version: str,
    body: LifecycleIn,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
) -> PluginVersionDetailOut:
    """Move a version along the lifecycle (draft -> validated -> approved -> active ...;
    revoked is terminal). Audited."""
    p = await _plugin_or_404(db, plugin_id)
    try:
        v = await registry.transition(
            db,
            plugin_id,
            version,
            body.to,
            actor=f"user:{admin.user.id}",
            reason=body.reason,
            actor_user_id=admin.user.id,
            client=ClientInfo.from_request(request),
        )
    except registry.RegistryError as exc:
        await db.rollback()
        raise _err(exc) from exc
    await db.commit()
    return await _version_detail(db, p, v, admin=True)
