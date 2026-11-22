"""Service principal management, inside the caller's tenant."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import Field, field_validator
from sqlalchemy import select

from sentrel.errors import NotFound
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.models import ServicePrincipal
from sentrel.identity.principal import SERVICE_SCOPES, Principal
from sentrel.identity.service_keys import generate_key
from sentrel.schemas import CamelModel, StorableText

router = APIRouter(prefix="/service-principals", tags=["service-principals"])

ManagePrincipals = Annotated[Principal, Depends(require("principals:manage"))]


class ServicePrincipalCreate(CamelModel):
    name: Annotated[StorableText, Field(min_length=1, max_length=200)]
    scopes: Annotated[list[StorableText], Field(min_length=1, max_length=32)]

    @field_validator("scopes")
    @classmethod
    def _known_scopes(cls, scopes: list[str]) -> list[str]:
        unknown = sorted(set(scopes) - SERVICE_SCOPES)
        if unknown:
            raise ValueError(f"unknown scopes: {', '.join(unknown)}")
        return sorted(set(scopes))


class ServicePrincipalOut(CamelModel):
    id: UUID
    name: str
    scopes: list[str]
    key_prefix: str
    created_at: datetime


class ServicePrincipalCreated(ServicePrincipalOut):
    key: str  # returned here and nowhere else


def _out(row: ServicePrincipal) -> ServicePrincipalOut:
    return ServicePrincipalOut(
        id=row.id,
        name=row.name,
        scopes=sorted(row.scopes),
        key_prefix=row.key_prefix,
        created_at=row.created_at,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ServicePrincipalCreated,
    summary="Create a service key with chosen scopes (the key is shown once)",
)
async def create_service_principal(
    body: ServicePrincipalCreate, principal: ManagePrincipals, db: TenantDb
) -> ServicePrincipalCreated:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    key, prefix, key_hash = generate_key()
    row = ServicePrincipal(
        tenant_id=principal.tenant_id,
        name=body.name,
        key_prefix=prefix,
        key_hash=key_hash,
        scopes=body.scopes,
    )
    db.add(row)
    await db.flush()
    return ServicePrincipalCreated(**_out(row).model_dump(), key=key)


@router.get(
    "",
    response_model=list[ServicePrincipalOut],
    summary="List the tenant's service keys (never the keys themselves)",
)
async def list_service_principals(
    principal: ManagePrincipals, db: TenantDb
) -> list[ServicePrincipalOut]:
    rows = await db.scalars(
        select(ServicePrincipal)
        .where(
            ServicePrincipal.tenant_id == principal.tenant_id,
            ServicePrincipal.revoked_at.is_(None),
        )
        .order_by(ServicePrincipal.created_at, ServicePrincipal.id)
    )
    return [_out(row) for row in rows]


@router.delete(
    "/{principal_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Revoke a service key"
)
async def revoke_service_principal(
    principal_id: UUID, principal: ManagePrincipals, db: TenantDb
) -> Response:
    """Revoke a key. Another tenant's, unknown, and already-revoked ids are all 404."""
    row = (
        await db.scalars(
            select(ServicePrincipal).where(
                ServicePrincipal.id == principal_id,
                ServicePrincipal.tenant_id == principal.tenant_id,
                ServicePrincipal.revoked_at.is_(None),
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFound("Service principal not found")
    row.revoked_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
