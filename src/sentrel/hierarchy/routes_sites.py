"""Sites: the tenant's physical locations."""

from datetime import UTC, datetime
from functools import cache
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, Response, status
from pydantic import field_validator, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.control.models import ZoneSchedule
from sentrel.devices.cascade import soft_delete_devices, soft_delete_schedules
from sentrel.devices.models import Device, Gateway
from sentrel.errors import Conflict, NotFound
from sentrel.hierarchy.models import Site, Zone
from sentrel.hierarchy.plan import PlanSize, stored
from sentrel.identity.deps import TenantDb, require, tenant_id_of
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page, Slug

router = APIRouter(prefix="/sites", tags=["sites"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_SLUG_UNIQUE = "uq_sites_tenant_id_slug_live"


@cache
def _canonical_timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def valid_timezone(name: str) -> str:
    """``name`` if it is a canonical IANA zone name, spelled exactly.

    ``ZoneInfo`` alone would do on Linux, but a case-insensitive filesystem (a Mac) also
    resolves ``america/new_york``, which then fails on the Linux image.
    """
    if name not in _canonical_timezones():
        raise ValueError("not a valid IANA time zone name")
    return name


class SiteCreate(CamelModel):
    slug: Slug
    name: Name
    timezone: str
    plan: PlanSize | None = None

    _timezone = field_validator("timezone")(valid_timezone)


class SiteUpdate(CamelPatchModel):
    name: Name | None = None
    timezone: str | None = None
    plan: PlanSize | None = None

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str | None) -> str | None:
        return None if value is None else valid_timezone(value)

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        if self.name is None and "name" in self.model_fields_set:
            raise ValueError("name cannot be null")
        if self.timezone is None and "timezone" in self.model_fields_set:
            raise ValueError("timezone cannot be null")
        return self


class SiteOut(CamelModel):
    id: UUID
    slug: str
    name: str
    timezone: str
    write_locked: bool
    plan: PlanSize | None
    created_at: datetime
    updated_at: datetime


def _out(site: Site) -> SiteOut:
    return SiteOut(
        id=site.id,
        slug=site.slug,
        name=site.name,
        timezone=site.timezone,
        write_locked=site.write_locked,
        plan=None if site.plan is None else PlanSize.model_validate(site.plan),
        created_at=site.created_at,
        updated_at=site.updated_at,
    )


async def load_site(
    db: AsyncSession, site_id: UUID, lock: Literal["share", "update"] | None = None
) -> Site:
    """The live site with this id in the caller's tenant, or NotFound (RLS hides other tenants).

    ``lock="share"`` is for creating a child (zone, gateway); ``lock="update"`` for deleting the
    site. The two conflict, so a child is never created under a site being deleted. The live
    check runs after the lock is granted, so a waiting create sees the delete and gets NotFound.
    """
    stmt = select(Site).where(Site.id == site_id, Site.deleted_at.is_(None))
    if lock == "share":
        stmt = stmt.with_for_update(read=True, of=Site)
    elif lock == "update":
        stmt = stmt.with_for_update(of=Site)
    site = (await db.scalars(stmt)).one_or_none()
    if site is None:
        raise NotFound("Site not found")
    return site


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=SiteOut,
    summary="Create a site with its time zone",
)
async def create_site(body: SiteCreate, principal: WriteHierarchy, db: TenantDb) -> SiteOut:
    tenant_id = tenant_id_of(principal)
    site = Site(
        tenant_id=tenant_id,
        slug=body.slug,
        name=body.name,
        timezone=body.timezone,
        plan=stored(body.plan),
    )
    db.add(site)
    try:
        await db.flush()
    except IntegrityError as exc:
        if _SLUG_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("slug_taken", "That slug is already in use") from None
    return _out(site)


@router.get("", response_model=Page[SiteOut], summary="List the tenant's sites")
async def list_sites(principal: ReadHierarchy, db: TenantDb, params: PageQuery) -> Page[SiteOut]:
    stmt = select(Site).where(Site.tenant_id == principal.tenant_id, Site.deleted_at.is_(None))
    sites, next_cursor = await paginate(db, stmt, Site, params)
    return Page[SiteOut](items=[_out(s) for s in sites], next_cursor=next_cursor)


@router.get("/{site_id}", response_model=SiteOut, summary="Read one site")
async def get_site(site_id: UUID, principal: ReadHierarchy, db: TenantDb) -> SiteOut:
    return _out(await load_site(db, site_id))


@router.patch("/{site_id}", response_model=SiteOut, summary="Change a site's name or time zone")
async def update_site(
    site_id: UUID, body: SiteUpdate, principal: WriteHierarchy, db: TenantDb
) -> SiteOut:
    site = await load_site(db, site_id)
    if body.name is not None:
        site.name = body.name
    if body.timezone is not None:
        site.timezone = body.timezone
    if "plan" in body.model_fields_set:
        site.plan = stored(body.plan)
    await db.flush()
    return _out(site)


@router.delete("/{site_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a site")
async def delete_site(site_id: UUID, principal: WriteHierarchy, db: TenantDb) -> Response:
    site = await load_site(db, site_id, lock="update")
    now = datetime.now(UTC)
    await db.execute(
        update(Zone)
        .where(Zone.site_id == site.id, Zone.deleted_at.is_(None))
        .values(deleted_at=now)
    )
    await soft_delete_schedules(
        db, ZoneSchedule.zone_id.in_(select(Zone.id).where(Zone.site_id == site.id)), now
    )
    # Devices before gateways: the order every cascade locks them in.
    deleted = await soft_delete_devices(
        db, Device.zone_id.in_(select(Zone.id).where(Zone.site_id == site.id)), now
    )
    deleted.gateway_ids |= set(
        (
            await db.scalars(
                update(Gateway)
                .where(Gateway.site_id == site.id, Gateway.deleted_at.is_(None))
                .values(deleted_at=now)
                .returning(Gateway.id)
            )
        ).all()
    )
    site.deleted_at = now
    # Last, once every row this delete changes is locked: see clear_for_targets.
    await deleted.clear_alarms(db, now)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
