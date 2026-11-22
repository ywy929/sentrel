"""Tenant administration. Platform admins only; runs in system scope."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.db.deps import SystemDb
from sentrel.errors import Conflict, NotFound
from sentrel.identity.deps import require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page, Slug
from sentrel.tenancy.models import Tenant

router = APIRouter(prefix="/tenants", tags=["tenants"])

ManageTenants = Annotated[Principal, Depends(require("tenants:manage"))]


class TenantCreate(CamelModel):
    slug: Slug
    name: Name


class TenantUpdate(CamelPatchModel):
    name: Name


class TenantOut(CamelModel):
    id: UUID
    slug: str
    name: str
    created_at: datetime
    updated_at: datetime


def _out(row: Tenant) -> TenantOut:
    return TenantOut(
        id=row.id,
        slug=row.slug,
        name=row.name,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _live_tenant(db: AsyncSession, tenant_id: UUID) -> Tenant:
    row = (
        await db.scalars(select(Tenant).where(Tenant.id == tenant_id, Tenant.deleted_at.is_(None)))
    ).one_or_none()
    if row is None:
        raise NotFound("Tenant not found")
    return row


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=TenantOut,
    summary="Create a tenant (platform administration)",
)
async def create_tenant(body: TenantCreate, _: ManageTenants, db: SystemDb) -> TenantOut:
    row = Tenant(slug=body.slug, name=body.name)
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        # The only unique constraint on tenants is the live-slug index. The raise unwinds the
        # request transaction, which rolls back.
        raise Conflict("slug_taken", "A tenant with this slug already exists") from None
    return _out(row)


@router.get(
    "", response_model=Page[TenantOut], summary="List the tenants (platform administration)"
)
async def list_tenants(_: ManageTenants, db: SystemDb, params: PageQuery) -> Page[TenantOut]:
    rows, next_cursor = await paginate(
        db, select(Tenant).where(Tenant.deleted_at.is_(None)), Tenant, params
    )
    return Page[TenantOut](items=[_out(r) for r in rows], next_cursor=next_cursor)


@router.get(
    "/{tenant_id}", response_model=TenantOut, summary="Read one tenant (platform administration)"
)
async def get_tenant(tenant_id: UUID, _: ManageTenants, db: SystemDb) -> TenantOut:
    return _out(await _live_tenant(db, tenant_id))


@router.patch(
    "/{tenant_id}", response_model=TenantOut, summary="Rename a tenant (platform administration)"
)
async def update_tenant(
    tenant_id: UUID, body: TenantUpdate, _: ManageTenants, db: SystemDb
) -> TenantOut:
    row = await _live_tenant(db, tenant_id)
    row.name = body.name
    await db.flush()
    return _out(row)


@router.delete(
    "/{tenant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a tenant (platform administration)",
)
async def delete_tenant(tenant_id: UUID, _: ManageTenants, db: SystemDb) -> Response:
    row = await _live_tenant(db, tenant_id)
    row.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
