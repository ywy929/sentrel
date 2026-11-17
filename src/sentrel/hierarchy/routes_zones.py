"""Zones: areas inside a site. Every route first confirms the parent site is live and visible."""

from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.errors import Conflict, NotFound
from sentrel.hierarchy.models import Site, Zone
from sentrel.hierarchy.routes_sites import load_site
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Page

router = APIRouter(tags=["zones"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_NAME_UNIQUE = "uq_zones_site_id_name_live"
_NAME_MAX = 80


def _clean_name(value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= _NAME_MAX:
        raise ValueError(f"name must be 1 to {_NAME_MAX} characters after trimming")
    return value


class ZoneCreate(CamelModel):
    name: str
    description: str | None = None

    _name = field_validator("name")(_clean_name)


class ZoneUpdate(CamelPatchModel):
    name: str | None = None
    description: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return None if value is None else _clean_name(value)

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
    created_at: datetime
    updated_at: datetime


def _out(zone: Zone) -> ZoneOut:
    return ZoneOut(
        id=zone.id,
        site_id=zone.site_id,
        name=zone.name,
        description=zone.description,
        created_at=zone.created_at,
        updated_at=zone.updated_at,
    )


async def _load_zone(db: AsyncSession, zone_id: UUID) -> Zone:
    """A live zone whose site is also live; anything else (or another tenant's) is NotFound."""
    zone = (
        await db.scalars(
            select(Zone)
            .join(Site, Site.id == Zone.site_id)
            .where(Zone.id == zone_id, Zone.deleted_at.is_(None), Site.deleted_at.is_(None))
        )
    ).one_or_none()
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


@router.post("/sites/{site_id}/zones", status_code=status.HTTP_201_CREATED, response_model=ZoneOut)
async def create_zone(
    site_id: UUID, body: ZoneCreate, principal: WriteHierarchy, db: TenantDb
) -> ZoneOut:
    site = await load_site(db, site_id)
    zone = Zone(
        tenant_id=site.tenant_id, site_id=site.id, name=body.name, description=body.description
    )
    db.add(zone)
    await _flush(db)
    return _out(zone)


@router.get("/sites/{site_id}/zones", response_model=Page[ZoneOut])
async def list_zones(
    site_id: UUID, principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[ZoneOut]:
    site = await load_site(db, site_id)
    stmt = select(Zone).where(Zone.site_id == site.id, Zone.deleted_at.is_(None))
    zones, next_cursor = await paginate(db, stmt, Zone, params)
    return Page[ZoneOut](items=[_out(z) for z in zones], next_cursor=next_cursor)


@router.get("/zones/{zone_id}", response_model=ZoneOut)
async def get_zone(zone_id: UUID, principal: ReadHierarchy, db: TenantDb) -> ZoneOut:
    return _out(await _load_zone(db, zone_id))


@router.patch("/zones/{zone_id}", response_model=ZoneOut)
async def update_zone(
    zone_id: UUID, body: ZoneUpdate, principal: WriteHierarchy, db: TenantDb
) -> ZoneOut:
    zone = await _load_zone(db, zone_id)
    if body.name is not None:
        zone.name = body.name
    if "description" in body.model_fields_set:
        zone.description = body.description
    await _flush(db)
    return _out(zone)


@router.delete("/zones/{zone_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_zone(zone_id: UUID, principal: WriteHierarchy, db: TenantDb) -> Response:
    zone = await _load_zone(db, zone_id)
    zone.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
