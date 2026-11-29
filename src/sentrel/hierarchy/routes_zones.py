"""Zones: areas inside a site. Every route first confirms the parent site is live and visible."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.control.models import ZoneSchedule
from sentrel.devices.cascade import soft_delete_devices, soft_delete_schedules
from sentrel.devices.models import Device
from sentrel.errors import Conflict, NotFound
from sentrel.hierarchy.models import Site, Zone
from sentrel.hierarchy.plan import PlanRect, stored
from sentrel.hierarchy.routes_sites import load_site
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Description, Name, Page

router = APIRouter(tags=["zones"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_NAME_UNIQUE = "uq_zones_site_id_name_live"


class ZoneCreate(CamelModel):
    name: Name
    description: Description | None = None
    plan: PlanRect | None = None


class ZoneUpdate(CamelPatchModel):
    name: Name | None = None
    description: Description | None = None
    plan: PlanRect | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        if self.name is None and "name" in self.model_fields_set:
            raise ValueError("name cannot be null")
        return self


class ZoneOut(CamelModel):
    id: UUID
    site_id: UUID
    name: str
    description: str | None
    plan: PlanRect | None
    created_at: datetime
    updated_at: datetime


def _out(zone: Zone) -> ZoneOut:
    return ZoneOut(
        id=zone.id,
        site_id=zone.site_id,
        name=zone.name,
        description=zone.description,
        plan=None if zone.plan is None else PlanRect.model_validate(zone.plan),
        created_at=zone.created_at,
        updated_at=zone.updated_at,
    )


async def load_zone(
    db: AsyncSession, zone_id: UUID, lock: Literal["share", "update"] | None = None
) -> Zone:
    """A live zone whose site is also live; anything else (or another tenant's) is NotFound.

    ``lock="share"`` is for creating or moving a device into the zone; ``lock="update"`` for
    deleting it. Only the zone row is locked. A caller that also writes a row referencing the
    site (device create inserting a self_reporting gateway) takes a key share lock on the site
    through that foreign key, so it must lock the site ``FOR SHARE`` before the zone, the order
    site delete locks them in; otherwise the two can deadlock.
    """
    stmt = (
        select(Zone)
        .join(Site, Site.id == Zone.site_id)
        .where(Zone.id == zone_id, Zone.deleted_at.is_(None), Site.deleted_at.is_(None))
    )
    if lock == "share":
        stmt = stmt.with_for_update(read=True, of=Zone)
    elif lock == "update":
        stmt = stmt.with_for_update(of=Zone)
    zone = (await db.scalars(stmt)).one_or_none()
    if zone is None:
        raise NotFound("Zone not found")
    return zone


async def _flush(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        if _NAME_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("name_taken", "A zone with that name already exists in this site") from None


@router.post(
    "/sites/{site_id}/zones",
    status_code=status.HTTP_201_CREATED,
    response_model=ZoneOut,
    summary="Create a zone in a site",
)
async def create_zone(
    site_id: UUID, body: ZoneCreate, principal: WriteHierarchy, db: TenantDb
) -> ZoneOut:
    site = await load_site(db, site_id, lock="share")
    zone = Zone(
        tenant_id=site.tenant_id,
        site_id=site.id,
        name=body.name,
        description=body.description,
        plan=stored(body.plan),
    )
    db.add(zone)
    await _flush(db)
    return _out(zone)


@router.get("/sites/{site_id}/zones", response_model=Page[ZoneOut], summary="List a site's zones")
async def list_zones(
    site_id: UUID, principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[ZoneOut]:
    site = await load_site(db, site_id)
    stmt = select(Zone).where(Zone.site_id == site.id, Zone.deleted_at.is_(None))
    zones, next_cursor = await paginate(db, stmt, Zone, params)
    return Page[ZoneOut](items=[_out(z) for z in zones], next_cursor=next_cursor)


@router.get("/zones/{zone_id}", response_model=ZoneOut, summary="Read one zone")
async def get_zone(zone_id: UUID, principal: ReadHierarchy, db: TenantDb) -> ZoneOut:
    return _out(await load_zone(db, zone_id))


@router.patch(
    "/zones/{zone_id}", response_model=ZoneOut, summary="Change a zone's name or description"
)
async def update_zone(
    zone_id: UUID, body: ZoneUpdate, principal: WriteHierarchy, db: TenantDb
) -> ZoneOut:
    zone = await load_zone(db, zone_id)
    if body.name is not None:
        zone.name = body.name
    if "description" in body.model_fields_set:
        zone.description = body.description
    if "plan" in body.model_fields_set:
        zone.plan = stored(body.plan)
    await _flush(db)
    return _out(zone)


@router.delete("/zones/{zone_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a zone")
async def delete_zone(zone_id: UUID, principal: WriteHierarchy, db: TenantDb) -> Response:
    zone = await load_zone(db, zone_id, lock="update")
    now = datetime.now(UTC)
    deleted = await soft_delete_devices(db, Device.zone_id == zone.id, now)
    await soft_delete_schedules(db, ZoneSchedule.zone_id == zone.id, now)
    zone.deleted_at = now
    await deleted.clear_alarms(db, now)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
