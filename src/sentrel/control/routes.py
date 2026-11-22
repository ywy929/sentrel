"""Control routes: arming and disarming a site's write lock, and its audit trail."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import select

from sentrel.control.models import SiteWriteLockEvent
from sentrel.control.write_lock import set_write_lock
from sentrel.hierarchy.routes_sites import SiteOut, _out, load_site
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, Page

router = APIRouter(prefix="/sites", tags=["control"])

Arm = Annotated[Principal, Depends(require("control:arm"))]
ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]


class WriteLockSet(CamelModel):
    locked: bool


class WriteLockEventOut(CamelModel):
    id: UUID
    locked_before: bool
    locked_after: bool
    changed_by_user_id: UUID | None
    changed_by_principal_id: UUID | None
    created_at: datetime


@router.put(
    "/{site_id}/write-lock",
    response_model=SiteOut,
    summary="Lock or unlock a site for commands (audited)",
)
async def put_write_lock(
    site_id: UUID, body: WriteLockSet, principal: Arm, db: TenantDb
) -> SiteOut:
    site = await load_site(db, site_id, lock="update")
    await set_write_lock(db, site, body.locked, principal)
    return _out(site)


@router.get(
    "/{site_id}/write-lock-events",
    response_model=Page[WriteLockEventOut],
    summary="List a site's write-lock changes, newest first",
)
async def list_write_lock_events(
    site_id: UUID, principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[WriteLockEventOut]:
    await load_site(db, site_id)
    stmt = select(SiteWriteLockEvent).where(SiteWriteLockEvent.site_id == site_id)
    events, next_cursor = await paginate(db, stmt, SiteWriteLockEvent, params, newest_first=True)
    return Page[WriteLockEventOut](
        items=[
            WriteLockEventOut(
                id=e.id,
                locked_before=e.locked_before,
                locked_after=e.locked_after,
                changed_by_user_id=e.changed_by_user_id,
                changed_by_principal_id=e.changed_by_principal_id,
                created_at=e.created_at,
            )
            for e in events
        ],
        next_cursor=next_cursor,
    )
