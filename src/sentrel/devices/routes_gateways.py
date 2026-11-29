"""Gateways: how readings reach the platform. Created directly only as physical or vendor_cloud."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import AfterValidator, StringConstraints, model_validator
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.store import clear_for_targets
from sentrel.broker.credentials import issue_secret
from sentrel.broker.topics import uplink_topic
from sentrel.devices.models import Device, Gateway, GatewayKind, Transport
from sentrel.errors import BadRequest, Conflict, NotFound
from sentrel.hierarchy.models import Site
from sentrel.hierarchy.plan import PlanPoint, stored
from sentrel.hierarchy.routes_sites import load_site
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page, storable_text
from sentrel.vendors.routes import load_integration

router = APIRouter(tags=["gateways"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_HARDWARE_UNIQUE = "uq_gateways_tenant_id_hardware_id_live"
HardwareId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
    AfterValidator(storable_text),
]
_DEFAULT_TRANSPORT: dict[str, Transport] = {"physical": "broker", "vendor_cloud": "vendor_api"}


class GatewayCreate(CamelModel):
    kind: Literal["physical", "vendor_cloud"]
    name: Name
    transport: Transport | None = None
    hardware_id: HardwareId | None = None
    integration_id: UUID | None = None
    plan: PlanPoint | None = None

    @model_validator(mode="after")
    def _transport_matches_kind(self) -> Self:
        if (self.kind == "vendor_cloud") != (self.integration_id is not None):
            raise ValueError("integrationId is required for, and only for, a vendor_cloud gateway")
        expected = _DEFAULT_TRANSPORT[self.kind]
        if self.transport is None:
            self.transport = expected
        elif self.transport != expected:
            raise ValueError(f"a {self.kind} gateway uses the {expected} transport")
        return self


class GatewayUpdate(CamelPatchModel):
    name: Name | None = None
    plan: PlanPoint | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null")
        return self


class PullMarkers(CamelModel):
    last_pulled_at: datetime | None
    last_attempt_at: datetime | None
    consecutive_failures: int
    last_error: dict[str, Any] | None


class GatewayOut(CamelModel):
    id: UUID
    site_id: UUID
    kind: GatewayKind
    transport: Transport
    name: str
    hardware_id: str | None
    broker_credentials_issued_at: datetime | None
    integration_id: UUID | None
    pull: PullMarkers | None
    plan: PlanPoint | None
    created_at: datetime
    updated_at: datetime


def _out(gateway: Gateway) -> GatewayOut:
    return GatewayOut(
        id=gateway.id,
        site_id=gateway.site_id,
        kind=gateway.kind,
        transport=gateway.transport,
        name=gateway.name,
        hardware_id=gateway.hardware_id,
        broker_credentials_issued_at=gateway.broker_secret_issued_at,
        integration_id=gateway.integration_id,
        pull=(
            PullMarkers(
                last_pulled_at=gateway.last_pulled_at,
                last_attempt_at=gateway.last_pull_attempt_at,
                consecutive_failures=gateway.consecutive_pull_failures,
                last_error=gateway.last_pull_error,
            )
            if gateway.kind == "vendor_cloud"
            else None
        ),
        plan=None if gateway.plan is None else PlanPoint.model_validate(gateway.plan),
        created_at=gateway.created_at,
        updated_at=gateway.updated_at,
    )


async def load_gateway(
    db: AsyncSession, gateway_id: UUID, lock: Literal["share", "update"] | None = None
) -> Gateway:
    """A live gateway whose site is also live; anything else (or another tenant's) is NotFound.

    ``lock="share"`` is for creating a device on the gateway; ``lock="update"`` for deleting
    it. The two conflict, so a gateway is never deleted while a device is being added to it.
    """
    stmt = (
        select(Gateway)
        .join(Site, Site.id == Gateway.site_id)
        .where(Gateway.id == gateway_id, Gateway.deleted_at.is_(None), Site.deleted_at.is_(None))
    )
    if lock == "share":
        stmt = stmt.with_for_update(read=True, of=Gateway)
    elif lock == "update":
        stmt = stmt.with_for_update(key_share=True, of=Gateway)
    gateway = (await db.scalars(stmt)).one_or_none()
    if gateway is None:
        raise NotFound("Gateway not found")
    return gateway


async def _flush(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        if _HARDWARE_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("hardware_id_taken", "That hardware id is already in use") from None


@router.post(
    "/sites/{site_id}/gateways",
    status_code=status.HTTP_201_CREATED,
    response_model=GatewayOut,
    summary="Create a physical or vendor-cloud gateway in a site",
)
async def create_gateway(
    site_id: UUID, body: GatewayCreate, principal: WriteHierarchy, db: TenantDb
) -> GatewayOut:
    site = await load_site(db, site_id, lock="share")
    if body.transport is None:  # filled in by the validator
        raise RuntimeError("the gateway transport was not filled in")
    if body.integration_id is not None:
        await load_integration(db, body.integration_id, lock="share")
    gateway = Gateway(
        tenant_id=site.tenant_id,
        site_id=site.id,
        kind=body.kind,
        transport=body.transport,
        name=body.name,
        hardware_id=body.hardware_id,
        integration_id=body.integration_id,
        plan=stored(body.plan),
    )
    db.add(gateway)
    await _flush(db)
    return _out(gateway)


@router.get(
    "/sites/{site_id}/gateways", response_model=Page[GatewayOut], summary="List a site's gateways"
)
async def list_gateways(
    site_id: UUID,
    principal: ReadHierarchy,
    db: TenantDb,
    params: PageQuery,
    kind: Annotated[GatewayKind | None, Query()] = None,
) -> Page[GatewayOut]:
    site = await load_site(db, site_id)
    stmt = select(Gateway).where(Gateway.site_id == site.id, Gateway.deleted_at.is_(None))
    if kind is not None:
        stmt = stmt.where(Gateway.kind == kind)
    rows, next_cursor = await paginate(db, stmt, Gateway, params)
    return Page[GatewayOut](items=[_out(g) for g in rows], next_cursor=next_cursor)


@router.get(
    "/gateways/{gateway_id}",
    response_model=GatewayOut,
    summary="Read one gateway, with its vendor pull markers",
)
async def get_gateway(gateway_id: UUID, principal: ReadHierarchy, db: TenantDb) -> GatewayOut:
    return _out(await load_gateway(db, gateway_id))


@router.patch(
    "/gateways/{gateway_id}", response_model=GatewayOut, summary="Rename or place a gateway"
)
async def update_gateway(
    gateway_id: UUID, body: GatewayUpdate, principal: WriteHierarchy, db: TenantDb
) -> GatewayOut:
    gateway = await load_gateway(db, gateway_id)
    if gateway.kind == "self_reporting":
        raise BadRequest(
            "self_reporting_gateway",
            "A self_reporting gateway is named after its device; rename the device instead",
        )
    if body.name is not None:
        gateway.name = body.name
    if "plan" in body.model_fields_set:
        gateway.plan = stored(body.plan)
    await db.flush()
    return _out(gateway)


@router.delete(
    "/gateways/{gateway_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a gateway with no live devices",
)
async def delete_gateway(gateway_id: UUID, principal: WriteHierarchy, db: TenantDb) -> Response:
    """Refused while any live device reports through it, self_reporting gateways included:
    those go away only with their device."""
    gateway = await load_gateway(db, gateway_id, lock="update")
    in_use = await db.scalar(
        select(exists().where(Device.gateway_id == gateway.id, Device.deleted_at.is_(None)))
    )
    if in_use:
        raise Conflict("gateway_in_use", "Devices still report through this gateway")
    now = datetime.now(UTC)
    gateway.deleted_at = now
    await db.flush()
    await clear_for_targets(db, gateway_ids=[gateway.id], reason="target_deleted", now=now)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class BrokerCredentials(CamelModel):
    username: str
    password: str
    topic: str
    issued_at: datetime


@router.post(
    "/gateways/{gateway_id}/broker-credentials",
    status_code=status.HTTP_201_CREATED,
    response_model=BrokerCredentials,
    summary="Issue a gateway's MQTT password (shown once; replaces the last)",
)
async def issue_broker_credentials(
    gateway_id: UUID, principal: WriteHierarchy, db: TenantDb
) -> BrokerCredentials:
    """A new broker secret for the gateway, shown once; it replaces any earlier one.

    Works for self_reporting gateways too, which are otherwise read-only.
    """
    gateway = await load_gateway(db, gateway_id, lock="update")
    if gateway.transport != "broker":
        raise BadRequest(
            "not_broker_gateway", "Only gateways on the broker transport have broker credentials"
        )
    secret, secret_hash = issue_secret()
    issued_at = datetime.now(UTC)
    gateway.broker_secret_hash = secret_hash
    gateway.broker_secret_issued_at = issued_at
    await db.flush()
    return BrokerCredentials(
        username=str(gateway.id),
        password=secret,
        topic=uplink_topic(gateway.id, "{externalId}"),
        issued_at=issued_at,
    )
