"""/api/v1/plugins: the shared capability registry (Phase 2, docs/platform/PLUGIN_REGISTRY.md).

Signed-in users read the catalogue, discovery and usage (usage is owner-scoped; admins see all).
Lifecycle transitions are admin + CSRF and audited (`plugin_lifecycle_<to>`). Responses never
carry handler source, file paths or secret values; `source_ref` is shown to admins only.

Phase 3 (docs/platform/phase3-notes/policy.md): validate, request-approval (ApprovalGate kind
`plugin.version`), activate, disable, revoke and bundle import. Each is admin + CSRF, takes an
`Idempotency-Key` (a replay returns the first result; another request under the same key is a
409) and is audited. Imported bundles are stored and never executed here.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.ui import ui_meta, ui_module
from app.auth.deps import AdminRequired, Current, DbSession
from app.models.plugins import Plugin, PluginVersion
from app.plugins import discovery, metrics, registry, validation, workflows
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
from app.services.approvals import ApprovalError, ApprovalGate
from app.services.audit import ClientInfo

UI_MODULE = ui_module("plugins", label="Plugins", group="platform", icon="puzzle", order=60)
router = APIRouter(prefix="/v1/plugins", tags=["plugins"])

registry.register_plugin_approvals()  # the ApprovalGate kind `plugin.version`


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
        if body.to is Lifecycle.revoked:  # the same path as /revoke (running executions)
            v, _ = await registry.revoke(
                db,
                plugin_id,
                version,
                reason=body.reason,
                category="other",
                actor=f"user:{admin.user.id}",
                actor_user_id=admin.user.id,
                client=ClientInfo.from_request(request),
            )
        else:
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


# --- Phase 3: validation, approval, activation, revocation, import ----------------------------

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]


class ReasonIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=300)


class RevokeIn(ReasonIn):
    category: Literal["security", "defect", "superseded", "other"] = "other"


class ImportIn(BaseModel):
    """A sandbox bundle (format aureon.bundle.v1): the manifest, the source files and the
    pinned lockfile (`name==version --hash=sha256:...` lines)."""

    model_config = ConfigDict(extra="forbid")

    manifest: dict[str, Any]
    files: dict[str, str] = Field(max_length=validation.MAX_FILES)
    lockfile: str = Field(default="", max_length=64_000)
    encoding: Literal["text", "base64"] = "text"


class CheckOut(BaseModel):
    name: str
    status: str


class ValidationOut(BaseModel):
    passed: bool
    digest: str | None
    checks: list[CheckOut]


class LifecycleActionOut(BaseModel):
    """The stable result of every Phase 3 lifecycle operation."""

    operation: Literal["validate", "request_approval", "activate", "disable", "revoke", "import"]
    plugin_id: str
    version: str
    lifecycle: str
    replayed: bool = False
    created: bool | None = None  # import: False = the identical bundle was already stored
    approval_id: str | None = None
    artifact_sha256: str | None = None
    validation: ValidationOut | None = None
    running_executions: int | None = None  # revoke: executions told to stop or flagged


def _result(
    op: str, row: Any, *, evidence: dict[str, Any] | None = None, **extra: Any
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "operation": op,
        "plugin_id": row.plugin_id,
        "version": row.version,
        "lifecycle": row.lifecycle,
        "artifact_sha256": row.artifact_sha256,
        "approval_id": str(row.approval_request_id) if row.approval_request_id else None,
        **extra,
    }
    if evidence is not None:
        out["validation"] = {
            "passed": bool(evidence.get("passed")),
            "digest": evidence.get("digest"),
            "checks": [
                {"name": c.get("name", ""), "status": c.get("status", "")}
                for c in evidence.get("checks", [])
            ],
        }
    return out


async def _replay(db: DbSession, admin: Any, key: str, digest: str) -> LifecycleActionOut | None:
    try:
        hit = await registry.find_replay(db, actor_user_id=admin.user.id, key=key, digest=digest)
    except registry.RegistryError as exc:
        raise _err(exc) from exc
    if hit is None:
        return None
    return LifecycleActionOut.model_validate({**hit.result, "replayed": True})


async def _finish(
    db: DbSession,
    admin: Any,
    key: str,
    digest: str,
    op: str,
    result: dict[str, Any],
) -> LifecycleActionOut:
    await registry.remember_request(
        db, actor_user_id=admin.user.id, key=key, digest=digest, operation=op,
        plugin_id=result["plugin_id"], version=result["version"], result=result,
    )  # fmt: skip
    try:
        await db.commit()
    except IntegrityError as exc:  # a concurrent request with the same key won
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "idempotency_conflict", "detail": "a request with this key is in flight"},
        ) from exc
    return LifecycleActionOut.model_validate(result)


@router.post(
    "/{plugin_id}/versions/{version}/validate",
    response_model=LifecycleActionOut,
    openapi_extra=ui_meta(label="Validate", kind="form", danger="approval"),
)
async def validate_plugin_version(
    plugin_id: str,
    version: str,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    idempotency_key: IdempotencyKey,
) -> LifecycleActionOut:
    """Run the validation pipeline (schema, dependencies, static security scan, integrity,
    declared tests in the sandbox) and record its evidence. Passing moves a draft to
    `validated`. Without a sandbox runner the test check fails (never run in-process)."""
    digest = registry.request_digest("validate", plugin_id, version, {})
    if (hit := await _replay(db, admin, idempotency_key, digest)) is not None:
        return hit
    ctx = validation.ValidationContext(
        runner=getattr(request.app.state, "sandbox_runner", None),
        settings=getattr(request.app.state, "settings", None),
    )
    try:
        row, evidence = await registry.validate(
            db, plugin_id, version, ctx=ctx, actor=f"user:{admin.user.id}",
            actor_user_id=admin.user.id, client=ClientInfo.from_request(request),
        )  # fmt: skip
    except registry.RegistryError as exc:
        await db.rollback()
        raise _err(exc) from exc
    return await _finish(
        db, admin, idempotency_key, digest, "validate",
        _result("validate", row, evidence=evidence),
    )  # fmt: skip


@router.post(
    "/{plugin_id}/versions/{version}/request-approval",
    response_model=LifecycleActionOut,
    openapi_extra=ui_meta(label="Request approval", kind="form", danger="approval"),
)
async def request_plugin_approval(
    plugin_id: str,
    version: str,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    idempotency_key: IdempotencyKey,
) -> LifecycleActionOut:
    """File an ApprovalGate request (kind `plugin.version`) for a validated version. The
    approval is decided on /api/v1/approvals (quorum, re-auth, drift check)."""
    digest = registry.request_digest("request_approval", plugin_id, version, {})
    if (hit := await _replay(db, admin, idempotency_key, digest)) is not None:
        return hit
    gate = ApprovalGate(request.app.state.sessionmaker, request.app.state.settings)
    try:
        row, _req = await registry.request_approval(
            db, gate, plugin_id, version, requested_by=admin.user.id,
            client=ClientInfo.from_request(request),
        )  # fmt: skip
    except registry.RegistryError as exc:
        await db.rollback()
        raise _err(exc) from exc
    except ApprovalError as exc:
        await db.rollback()
        raise HTTPException(exc.status, {"code": exc.code, "detail": exc.message}) from exc
    return await _finish(
        db, admin, idempotency_key, digest, "request_approval", _result("request_approval", row)
    )


async def _move(
    op: Literal["activate", "disable"],
    to: Lifecycle,
    plugin_id: str,
    version: str,
    body: ReasonIn,
    request: Request,
    admin: Any,
    db: DbSession,
    key: str,
) -> LifecycleActionOut:
    digest = registry.request_digest(op, plugin_id, version, body.model_dump())
    if (hit := await _replay(db, admin, key, digest)) is not None:
        return hit
    try:
        row = await registry.transition(
            db, plugin_id, version, to, actor=f"user:{admin.user.id}", reason=body.reason,
            actor_user_id=admin.user.id, client=ClientInfo.from_request(request),
        )  # fmt: skip
    except registry.RegistryError as exc:
        await db.rollback()
        raise _err(exc) from exc
    return await _finish(db, admin, key, digest, op, _result(op, row))


@router.post(
    "/{plugin_id}/versions/{version}/activate",
    response_model=LifecycleActionOut,
    openapi_extra=ui_meta(label="Activate", kind="form", danger="approval"),
)
async def activate_plugin_version(
    plugin_id: str,
    version: str,
    body: ReasonIn,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    idempotency_key: IdempotencyKey,
) -> LifecycleActionOut:
    """approved/disabled/deprecated -> active. An imported or generated version needs passed
    validation evidence, an executed `plugin.version` approval bound to that evidence and
    artifact, and its artifact re-hashing to the recorded sha256 (409 otherwise)."""
    return await _move(
        "activate", Lifecycle.active, plugin_id, version, body, request, admin, db,
        idempotency_key,
    )  # fmt: skip


@router.post(
    "/{plugin_id}/versions/{version}/disable",
    response_model=LifecycleActionOut,
    openapi_extra=ui_meta(label="Disable", kind="form", danger="approval"),
)
async def disable_plugin_version(
    plugin_id: str,
    version: str,
    body: ReasonIn,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    idempotency_key: IdempotencyKey,
) -> LifecycleActionOut:
    """active/deprecated -> disabled: new executions are refused; reversible."""
    return await _move(
        "disable", Lifecycle.disabled, plugin_id, version, body, request, admin, db,
        idempotency_key,
    )  # fmt: skip


@router.post(
    "/{plugin_id}/versions/{version}/revoke",
    response_model=LifecycleActionOut,
    openapi_extra=ui_meta(label="Revoke", kind="form", danger="approval"),
)
async def revoke_plugin_version(
    plugin_id: str,
    version: str,
    body: RevokeIn,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    idempotency_key: IdempotencyKey,
) -> LifecycleActionOut:
    """Revoke (terminal): new executions are refused with `plugin_revoked`; running ones get
    a `plugin_revoked` trace event (security + sandbox: cancelled at the next heartbeat;
    otherwise they finish flagged)."""
    digest = registry.request_digest("revoke", plugin_id, version, body.model_dump())
    if (hit := await _replay(db, admin, idempotency_key, digest)) is not None:
        return hit
    try:
        row, running = await registry.revoke(
            db, plugin_id, version, reason=body.reason, category=body.category,
            actor=f"user:{admin.user.id}", actor_user_id=admin.user.id,
            client=ClientInfo.from_request(request),
        )  # fmt: skip
    except registry.RegistryError as exc:
        await db.rollback()
        raise _err(exc) from exc
    return await _finish(
        db, admin, idempotency_key, digest, "revoke",
        _result("revoke", row, running_executions=len(running)),
    )  # fmt: skip


@router.post(
    "/imports",
    response_model=LifecycleActionOut,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=ui_meta(label="Import plugin bundle", kind="form", danger="approval"),
)
async def import_plugin_bundle(
    body: ImportIn,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    idempotency_key: IdempotencyKey,
) -> LifecycleActionOut:
    """Store a sandbox bundle and register it as a `draft` version (execution_mode sandbox,
    trust reviewed/untrusted). Nothing is imported or executed; validation and approval
    follow. Size limits: 64 files, 256 KiB a file, 2 MiB a bundle."""
    try:
        files = validation.decode_files(body.files, body.encoding)
        b = validation.build_bundle(body.manifest, files, body.lockfile)
    except validation.BundleError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"code": exc.code, "detail": exc.message}
        ) from exc
    m = b.manifest
    digest = registry.request_digest("import", m.plugin_id, m.version, {"sha256": b.sha256})
    if (hit := await _replay(db, admin, idempotency_key, digest)) is not None:
        return hit
    settings = request.app.state.settings
    try:
        row, created = await registry.import_bundle(
            db, b, actor=f"user:{admin.user.id}", actor_user_id=admin.user.id,
            client=ClientInfo.from_request(request),
            sandbox_image=getattr(settings, "SANDBOX_IMAGE", "") or None,
        )  # fmt: skip
    except registry.VersionConflict as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "version_conflict", "detail": "another bundle has this id@version"},
        ) from exc
    except registry.RegistryError as exc:
        await db.rollback()
        raise _err(exc) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"code": "conflict", "detail": "concurrent import"}
        ) from exc
    return await _finish(
        db, admin, idempotency_key, digest, "import", _result("import", row, created=created)
    )
