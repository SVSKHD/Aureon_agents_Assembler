"""Studio library: media and templates to use again (docs/54-studio.md).

GET   /brands/{brand}/library                      own items and those other brands share
POST  /brands/{brand}/library                      keep a file of a project
POST  /brands/{brand}/library/lookup               made before? by fingerprint or by recipe
POST  /brands/{brand}/library/templates            keep a scene as a template
GET|PATCH /brands/{brand}/library/{id}             one item; name, tags, rights, sharing, retiring
GET   /brands/{brand}/library/{id}/content         the file
POST  .../projects/{id}/library-assets             use a file in a project, without a copy
POST  .../projects/{id}/template-edits             a template as edits (nothing is saved)
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Header, Query, Response

from app.api.v1.studio import HIDDEN, FilesDep, Heavy, ProjectId, StudioRoute, asset_out
from app.api.v1.studio_editor import queue_work
from app.auth.deps import DbSession
from app.models.studio import StudioAsset, StudioLibraryItem
from app.schemas.studio import (
    StudioAssetOut,
    StudioJobOut,
    StudioLibraryIn,
    StudioLibraryItemOut,
    StudioLibraryKind,
    StudioLibraryPage,
    StudioLibraryPatch,
    StudioLibraryUseIn,
    StudioLookupIn,
    StudioLookupOut,
    StudioTemplateEditsOut,
    StudioTemplateIn,
    StudioTemplateUseIn,
)
from app.studio import library, projects, templates
from app.studio.access import BrandContext, CanEdit, CanView
from app.studio.errors import StudioError

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)


def _out(ctx: BrandContext, i: StudioLibraryItem, used: list[str] | None = None) -> Any:
    own = i.brand_id == ctx.brand
    return StudioLibraryItemOut(
        id=i.id, brand_id=i.brand_id, own=own, kind=i.kind, name=i.name, tags=i.tags,
        media_type=i.media_type, sha256=i.sha256, bytes=i.bytes, media=i.media,
        slots=(i.template or {}).get("slots"), rights=i.rights, license=i.license,
        attribution=i.attribution, license_expires=i.license_expires, shared=i.shared,
        retired=i.retired, source_id=i.source_id, recipe=i.recipe,
        # Another brand's project names stay with that brand.
        origin=i.origin if own else {}, used_in=used, created_at=i.created_at,
        url=f"/api/v1/studio/brands/{ctx.brand}/library/{i.id}/content" if i.path else None,
    )  # fmt: skip


@router.get("/brands/{brand}/library", response_model=StudioLibraryPage, openapi_extra=HIDDEN)
async def list_library(
    ctx: CanView,
    db: DbSession,
    kind: StudioLibraryKind | None = None,
    tag: Annotated[str | None, Query(max_length=40)] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    retired: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    """Newest first."""
    total, rows = await library.search(
        db, ctx.brand, kind=kind, tag=tag, words=q, retired=retired, offset=offset, limit=limit
    )
    return StudioLibraryPage(total=total, items=[_out(ctx, i) for i in rows])


@router.post(
    "/brands/{brand}/library",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def add_to_library(body: StudioLibraryIn, ctx: CanEdit, db: DbSession) -> Any:
    """Keep a file of a project. The job's result names the item; the same file is kept once."""
    await projects.get_project(db, ctx.brand, body.project_id)
    a = (await projects.get_assets(db, ctx.brand, body.project_id, [body.asset_id]))[body.asset_id]
    library.check_kind(body.kind, a)
    if body.rights == "cc_by" and not (body.attribution or a.attribution):
        raise StudioError(422, "attribution_required", "Name the author of a CC BY work.")
    if body.source_id is not None:
        await library.get(db, ctx.brand, body.source_id)
    payload = body.model_dump(mode="json")
    return await queue_work(db, ctx, body.project_id, "library", payload, repeat=True, active=False)


@router.post("/brands/{brand}/library/lookup", response_model=StudioLookupOut, openapi_extra=HIDDEN)
async def look_up(body: StudioLookupIn, ctx: CanView, db: DbSession) -> Any:
    """Ask before making or buying something: null means it does not exist yet."""
    i = await library.find(db, ctx.brand, sha256=body.sha256, recipe=body.recipe)
    return StudioLookupOut(item=_out(ctx, i) if i else None)


@router.post(
    "/brands/{brand}/library/templates",
    response_model=StudioLibraryItemOut,
    status_code=201,
    openapi_extra=HIDDEN,
)
async def add_template(body: StudioTemplateIn, ctx: CanEdit, db: DbSession) -> Any:
    """Keep one scene with its motion, effects and styles. Its files become slots."""
    rev = await projects.get_revision(db, ctx.brand, body.project_id, body.revision)
    if rev.timeline is None:
        raise StudioError(422, "flattened_project", "A flattened video has no scenes.")
    assets = await projects.get_assets(db, ctx.brand, body.project_id)
    item = StudioLibraryItem(
        brand_id=ctx.brand, kind="template", name=body.name, tags=body.tags, rights="own",
        template=templates.save(rev.timeline, body.scene_id, assets), created_by=ctx.user_id,
        origin={"project": body.project_id, "revision": body.revision, "scene": body.scene_id},
    )  # fmt: skip
    db.add(item)
    await db.flush()
    await db.refresh(item)
    ctx.record(db, "template_added", item=str(item.id), project=body.project_id)
    await db.commit()
    return _out(ctx, item)


@router.get(
    "/brands/{brand}/library/{item_id}", response_model=StudioLibraryItemOut, openapi_extra=HIDDEN
)
async def get_library_item(item_id: uuid.UUID, ctx: CanView, db: DbSession) -> Any:
    """One item, with this brand's projects that use it."""
    i = await library.get(db, ctx.brand, item_id)
    return _out(ctx, i, await library.used_in(db, ctx.brand, i))


@router.patch(
    "/brands/{brand}/library/{item_id}", response_model=StudioLibraryItemOut, openapi_extra=HIDDEN
)
async def change_library_item(
    item_id: uuid.UUID, body: StudioLibraryPatch, ctx: CanEdit, db: DbSession
) -> Any:
    """The file itself never changes. Sharing with the other brands takes the right to approve."""
    i = await library.get(db, ctx.brand, item_id, own=True, lock=True)
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    if changes.get("shared", i.shared) != i.shared and "approve" not in ctx.capabilities:
        raise StudioError(403, "capability_required", "Sharing needs the 'approve' permission.")
    changes = {k: v for k, v in changes.items() if v != getattr(i, k)}
    if (changes.get("rights") or i.rights) == "cc_by" and not changes.get(
        "attribution", i.attribution
    ):
        raise StudioError(422, "attribution_required", "Name the author of a CC BY work.")
    if changes:
        for k, v in changes.items():
            setattr(i, k, v)
        ctx.record(db, "library_changed", item=str(i.id), changed=sorted(changes))
        await db.flush()
    await db.commit()
    return _out(ctx, i)


@router.get(
    "/brands/{brand}/library/{item_id}/content",
    response_class=Response,
    responses={206: {"description": "Part of the file"}, 416: {"description": "Bad range"}},
    openapi_extra=HIDDEN,
)
async def library_content(
    item_id: uuid.UUID,
    ctx: CanView,
    db: DbSession,
    files: FilesDep,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    if_range: Annotated[str | None, Header()] = None,
) -> Response:
    """The file itself, with byte ranges for seeking."""
    i = await library.get(db, ctx.brand, item_id)
    await db.commit()
    if i.path is None:
        raise StudioError(404, "file_not_found", "A template has no file.")
    a = StudioAsset(
        id=str(i.id), path=i.path, media_type=i.media_type, sha256=i.sha256, bytes=i.bytes,
        mtime_ns=i.mtime_ns, inode=i.inode,
    )  # fmt: skip
    return await anyio.to_thread.run_sync(files.serve, a, range_header, if_range)


@router.post(
    "/brands/{brand}/projects/{project_id}/library-assets",
    response_model=StudioAssetOut,
    openapi_extra=HIDDEN,
)
async def use_library_item(
    project_id: ProjectId, body: StudioLibraryUseIn, ctx: CanEdit, db: DbSession
) -> Any:
    """The project's asset for this item, made on first use. Nothing is copied."""
    item = await library.get(db, ctx.brand, body.item_id)
    a, made = await library.attach(
        db, ctx.brand, project_id, item, asset_id=body.asset_id, actor=ctx.user_id
    )
    if made:
        ctx.record(db, "library_used", project=project_id, item=str(item.id), asset=a.id)
    await db.commit()
    return asset_out(a)


@router.post(
    "/brands/{brand}/projects/{project_id}/template-edits",
    response_model=StudioTemplateEditsOut,
    openapi_extra=HIDDEN,
)
async def template_edits(
    project_id: ProjectId, body: StudioTemplateUseIn, ctx: CanEdit, db: DbSession
) -> Any:
    """The template as edits for this project. Change texts in them, then send them to .../edits."""
    item = await library.get(db, ctx.brand, body.item_id)
    if item.template is None:
        raise StudioError(422, "no_template", "This item is a file, not a template.")
    rev = await projects.get_revision(db, ctx.brand, project_id, body.revision)
    if rev.timeline is None:
        raise StudioError(422, "flattened_project", "A flattened video has no scenes.")
    assets = await projects.get_assets(db, ctx.brand, project_id)
    edits, scene, warnings = templates.use(
        item.template, rev.timeline, assets, body.assets, body.index
    )
    return StudioTemplateEditsOut(
        base_revision=rev.number, scene_id=scene, edits=edits, warnings=warnings
    )
