"""Who may do what for which Studio brand (studio.brand_grants).

Every brand route depends on `brand_access(capability)`. The person is the signed-in Spasta user
(the existing session and CSRF checks). Without a grant the brand answers 404, administrators
included: an administrator manages grants (audited), and works on a brand through a grant too.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Path, Request
from sqlalchemy import select

from app.auth.deps import CsrfProtected, CurrentSession, DbSession
from app.models.studio import (
    CAPABILITIES,
    StudioBrand,
    StudioBrandGrant,
    StudioJob,
    StudioPublication,
)
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import context

BrandPath = Annotated[str, Path(pattern=r"^[a-z][a-z0-9]{1,39}$")]


@dataclass(frozen=True, slots=True)
class BrandContext:
    brand: str
    name: str
    user_id: uuid.UUID
    capabilities: frozenset[str]
    client: ClientInfo
    current: CurrentSession

    def record(self, db: DbSession, event: str, **details: Any) -> None:
        """An audit row in the current transaction, naming the person and the brand."""
        audit.record(
            db,
            f"studio.{event}",
            self.client,
            actor_user_id=self.user_id,
            details={"brand": self.brand, **details},
        )


async def _project_of(request: Request, db: DbSession, brand: str) -> str | None:
    """The project a change is for: named in the path, in the body, or by its job or its post."""
    at = request.path_params
    if pid := at.get("project_id"):
        return str(pid)
    for name, m in (("job_id", StudioJob), ("publication_id", StudioPublication)):
        if one := at.get(name):
            try:
                key = uuid.UUID(str(one))
            except ValueError:
                return None  # the route itself refuses it
            q = select(m.project_id).where(m.brand_id == brand, m.id == key)
            return await db.scalar(q)
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
        except ValueError:
            return None
        if isinstance(body, dict) and body.get("project_id"):
            return str(body["project_id"])
    return None


def brand_access(capability: str) -> Callable[..., Coroutine[Any, Any, BrandContext]]:
    if capability not in CAPABILITIES:
        raise ValueError(f"unknown capability {capability!r}")

    async def studio_brand(
        brand: BrandPath, request: Request, current: CsrfProtected, db: DbSession
    ) -> BrandContext:
        row = (
            await db.execute(
                select(StudioBrand.name, StudioBrandGrant.capabilities)
                .join(StudioBrandGrant, StudioBrandGrant.brand_id == StudioBrand.id)
                .where(
                    StudioBrand.id == brand,
                    StudioBrand.enabled,
                    StudioBrandGrant.user_id == current.user.id,
                )
            )
        ).first()
        if row is None:
            raise HTTPException(404, {"code": "brand_not_found", "message": "Brand not found."})
        caps = frozenset(row.capabilities)
        if capability not in caps:
            raise HTTPException(
                403,
                {
                    "code": "capability_required",
                    "message": f"You need the '{capability}' permission for {row.name}.",
                },
            )
        task = request.headers.get("X-Studio-Task")
        agent = task is not None or "X-Studio-Agent" in request.headers
        # Its tasks have rules of their own: a paused one may still say where it stopped.
        route = getattr(request.scope.get("route"), "path", "")
        if agent and request.method != "GET" and "{project_id}/tasks" not in route:
            if pid := await _project_of(request, db, brand):
                await context.may_write(db, brand, pid, task)
        return BrandContext(
            brand=brand,
            name=row.name,
            user_id=current.user.id,
            capabilities=caps,
            client=ClientInfo.from_request(request),
            current=current,
        )

    # Named after its permission, so that a route's dependencies say what it needs.
    studio_brand.__name__ = f"studio_brand_{capability}"
    return studio_brand


CanView = Annotated[BrandContext, Depends(brand_access("view"))]
CanEdit = Annotated[BrandContext, Depends(brand_access("edit"))]
CanApprove = Annotated[BrandContext, Depends(brand_access("approve"))]
CanPublish = Annotated[BrandContext, Depends(brand_access("publish"))]
CanConnect = Annotated[BrandContext, Depends(brand_access("connect"))]
