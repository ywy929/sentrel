"""Devices: what reports readings. Each sits in a zone, reports through a gateway in the same
site, and carries the channels of its device type."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import StringConstraints, TypeAdapter, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.store import clear_open, lock_target
from sentrel.catalogue.routes_device_types import load_device_type
from sentrel.catalogue.spec import ChannelSpec, DataType
from sentrel.changes.models import Change, ChannelFlag
from sentrel.changes.record import record
from sentrel.changes.schemas import FlagOut, flag_out
from sentrel.devices.cascade import soft_delete_devices
from sentrel.devices.channels import create_channels
from sentrel.devices.models import EXTERNAL_ID_PATTERN, Channel, Device, Gateway
from sentrel.devices.routes_gateways import load_gateway
from sentrel.errors import BadRequest, Conflict, NotFound, body_error
from sentrel.hierarchy.models import Site, Zone
from sentrel.hierarchy.plan import PlanPoint, stored
from sentrel.hierarchy.routes_sites import load_site
from sentrel.hierarchy.routes_zones import load_zone
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Note, Page

router = APIRouter(prefix="/devices", tags=["devices"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_EXTERNAL_ID_UNIQUE = "uq_devices_tenant_id_external_id_live"
_specs_adapter: TypeAdapter[list[ChannelSpec]] = TypeAdapter(list[ChannelSpec])

ExternalId = Annotated[str, StringConstraints(pattern=EXTERNAL_ID_PATTERN)]
"""What the device calls itself: 1 to 100 characters, case-sensitive, no spaces."""


class DeviceCreate(CamelModel):
    zone_id: UUID
    device_type_id: UUID
    external_id: ExternalId
    name: Name
    gateway_id: UUID | None = None
    plan: PlanPoint | None = None


class DeviceUpdate(CamelPatchModel):
    """Only the name, the zone, the in-service flag and the plan point can change; a type,
    gateway, or external id field is a 422. ``note`` says why (taking a device out of service,
    most often); it is kept on the change rows the patch writes."""

    name: Name | None = None
    zone_id: UUID | None = None
    in_service: bool | None = None
    plan: PlanPoint | None = None
    note: Note | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set - {"note"}:
            raise ValueError("at least one field other than note is required")
        for field in ("name", "zone_id", "in_service"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ChannelOut(CamelModel):
    key: str
    data_type: DataType
    unit: str | None


class DeviceOut(CamelModel):
    id: UUID
    zone_id: UUID
    gateway_id: UUID
    device_type_id: UUID
    external_id: str
    name: str
    in_service: bool
    plan: PlanPoint | None
    channels: list[ChannelOut]
    flags: list[FlagOut]
    # The note on the device's latest in-service change, if any.
    service_note: str | None
    created_at: datetime
    updated_at: datetime


def _out(
    device: Device,
    channels: Sequence[Channel],
    flags: Sequence[ChannelFlag] = (),
    service_note: str | None = None,
) -> DeviceOut:
    return DeviceOut(
        id=device.id,
        zone_id=device.zone_id,
        gateway_id=device.gateway_id,
        device_type_id=device.device_type_id,
        external_id=device.external_id,
        name=device.name,
        in_service=device.in_service,
        plan=None if device.plan is None else PlanPoint.model_validate(device.plan),
        channels=[
            ChannelOut(key=c.key, data_type=c.data_type, unit=c.unit)
            for c in sorted(channels, key=lambda c: c.key)
        ],
        flags=[flag_out(f) for f in sorted(flags, key=lambda f: f.channel_key)],
        service_note=service_note,
        created_at=device.created_at,
        updated_at=device.updated_at,
    )


async def _channels_of(db: AsyncSession, device_ids: list[UUID]) -> dict[UUID, list[Channel]]:
    by_device: dict[UUID, list[Channel]] = defaultdict(list)
    if device_ids:
        rows = await db.scalars(
            select(Channel)
            .where(Channel.device_id.in_(device_ids))
            .order_by(Channel.key.collate("C"))
        )
        for channel in rows:
            by_device[channel.device_id].append(channel)
    return by_device


async def _flags_and_notes(
    db: AsyncSession, device_ids: list[UUID]
) -> tuple[dict[UUID, list[ChannelFlag]], dict[UUID, str | None]]:
    flags: dict[UUID, list[ChannelFlag]] = defaultdict(list)
    notes: dict[UUID, str | None] = {}
    if device_ids:
        for flag in await db.scalars(
            select(ChannelFlag).where(ChannelFlag.device_id.in_(device_ids))
        ):
            flags[flag.device_id].append(flag)
        ranked = (
            select(
                Change.entity_id,
                Change.note,
                func.row_number()
                .over(
                    partition_by=Change.entity_id,
                    order_by=(Change.created_at.desc(), Change.id.desc()),
                )
                .label("rank"),
            )
            .where(
                Change.entity == "device",
                Change.field == "inService",
                Change.entity_id.in_(device_ids),
            )
            .subquery()
        )
        latest = select(ranked.c.entity_id, ranked.c.note).where(ranked.c.rank == 1)
        notes = {row.entity_id: row.note for row in await db.execute(latest)}
    return flags, notes


async def _device_out(db: AsyncSession, device: Device) -> DeviceOut:
    flags, notes = await _flags_and_notes(db, [device.id])
    return _out(
        device,
        (await _channels_of(db, [device.id]))[device.id],
        flags[device.id],
        notes.get(device.id),
    )


async def site_of_device(db: AsyncSession, device: Device) -> UUID | None:
    """The site of the device's zone, for the change history's site filter."""
    return await db.scalar(select(Zone.site_id).where(Zone.id == device.zone_id))


async def load_device(
    db: AsyncSession, device_id: UUID, lock: Literal["update"] | None = None
) -> Device:
    """A live device in a live zone and site; anything else (or another tenant's) is NotFound."""
    stmt = (
        select(Device)
        .join(Zone, Zone.id == Device.zone_id)
        .join(Site, Site.id == Zone.site_id)
        .where(
            Device.id == device_id,
            Device.deleted_at.is_(None),
            Zone.deleted_at.is_(None),
            Site.deleted_at.is_(None),
        )
    )
    if lock == "update":
        # populate_existing: a row read earlier in this transaction is refreshed, not reused.
        stmt = stmt.with_for_update(key_share=True, of=Device).execution_options(
            populate_existing=True
        )
    device = (await db.scalars(stmt)).one_or_none()
    if device is None:
        raise NotFound("Device not found")
    return device


def _site_mismatch() -> BadRequest:
    return BadRequest("site_mismatch", "The gateway and the zone are in different sites")


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=DeviceOut,
    summary="Create a device in a zone, behind a gateway or reporting for itself",
)
async def create_device(body: DeviceCreate, principal: WriteHierarchy, db: TenantDb) -> DeviceOut:
    # Every parent is read FOR SHARE, so none can be deleted, and the type's channels cannot
    # change, until this device and its channels are committed. Site first, then zone, type,
    # gateway: the order site delete locks them in. Inserting a self_reporting gateway takes a
    # key share lock on the site through its foreign key; holding the zone while waiting for
    # that would deadlock with a site delete waiting to update the zone.
    site_id = (await load_zone(db, body.zone_id)).site_id
    await load_site(db, site_id, lock="share")
    zone = await load_zone(db, body.zone_id, lock="share")
    device_type = await load_device_type(db, body.device_type_id, lock="share")
    if body.gateway_id is not None:
        gateway = await load_gateway(db, body.gateway_id, lock="share")
        if gateway.kind == "self_reporting":
            raise BadRequest(
                "gateway_not_shared", "A self_reporting gateway belongs to its own device"
            )
        if gateway.site_id != zone.site_id:
            raise _site_mismatch()
    else:
        gateway = Gateway(
            tenant_id=zone.tenant_id,
            site_id=zone.site_id,
            kind="self_reporting",
            transport="broker",
            name=body.name,
        )
        db.add(gateway)
        await db.flush()

    device = Device(
        tenant_id=zone.tenant_id,
        zone_id=zone.id,
        gateway_id=gateway.id,
        device_type_id=device_type.id,
        external_id=body.external_id,
        name=body.name,
        plan=stored(body.plan),
    )
    db.add(device)
    try:
        await db.flush()
    except IntegrityError as exc:
        if _EXTERNAL_ID_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("external_id_taken", "That external id is already in use") from None
    await create_channels(db, device, _specs_adapter.validate_python(device_type.channels))
    return await _device_out(db, device)


@router.get(
    "", response_model=Page[DeviceOut], summary="List devices, filtered by zone, gateway or type"
)
async def list_devices(
    principal: ReadHierarchy,
    db: TenantDb,
    params: PageQuery,
    zone_id: Annotated[UUID | None, Query(alias="zoneId")] = None,
    gateway_id: Annotated[UUID | None, Query(alias="gatewayId")] = None,
    device_type_id: Annotated[UUID | None, Query(alias="deviceTypeId")] = None,
) -> Page[DeviceOut]:
    stmt = select(Device).where(
        Device.tenant_id == principal.tenant_id, Device.deleted_at.is_(None)
    )
    if zone_id is not None:
        stmt = stmt.where(Device.zone_id == zone_id)
    if gateway_id is not None:
        stmt = stmt.where(Device.gateway_id == gateway_id)
    if device_type_id is not None:
        stmt = stmt.where(Device.device_type_id == device_type_id)
    rows, next_cursor = await paginate(db, stmt, Device, params)
    ids = [d.id for d in rows]
    channels = await _channels_of(db, ids)
    flags, notes = await _flags_and_notes(db, ids)
    return Page[DeviceOut](
        items=[_out(d, channels[d.id], flags[d.id], notes.get(d.id)) for d in rows],
        next_cursor=next_cursor,
    )


@router.get("/{device_id}", response_model=DeviceOut, summary="Read one device and its channels")
async def get_device(device_id: UUID, principal: ReadHierarchy, db: TenantDb) -> DeviceOut:
    return await _device_out(db, await load_device(db, device_id))


@router.patch(
    "/{device_id}",
    response_model=DeviceOut,
    summary="Rename, move or take a device in or out of service",
)
async def update_device(
    device_id: UUID, body: DeviceUpdate, principal: WriteHierarchy, db: TenantDb
) -> DeviceOut:
    # Zone before device, the order site and zone delete lock them in (zones, then their
    # devices). Holding the device while waiting for the zone would deadlock with them.
    zone: Zone | None = None
    if body.zone_id is not None:
        current = await load_device(db, device_id)
        if body.zone_id != current.zone_id:
            zone = await load_zone(db, body.zone_id, lock="share")
    # Re-read under the lock: the device may have been moved or deleted meanwhile.
    device = await load_device(db, device_id, lock="update")
    before = {
        "name": device.name,
        "zoneId": device.zone_id,
        "inService": device.in_service,
        "plan": device.plan,
    }
    if zone is not None and zone.id != device.zone_id:
        gateway_site = await db.scalar(
            select(Gateway.site_id).where(Gateway.id == device.gateway_id)
        )
        if gateway_site != zone.site_id:
            raise _site_mismatch()
        device.zone_id = zone.id
    leaving_service = body.in_service is False and device.in_service
    if body.in_service is not None:
        device.in_service = body.in_service
    if "plan" in body.model_fields_set:
        device.plan = stored(body.plan)
    if body.name is not None and body.name != device.name:
        device.name = body.name
        # A self_reporting gateway is named after its device and follows it. Device before
        # gateway: the order device delete and every cascade lock them in.
        await db.execute(
            update(Gateway)
            .where(Gateway.id == device.gateway_id, Gateway.kind == "self_reporting")
            .values(name=body.name)
        )
    site_id = await site_of_device(db, device)
    after = {
        "name": device.name,
        "zoneId": device.zone_id,
        "inService": device.in_service,
        "plan": device.plan,
    }
    recorded = [
        record(
            db,
            principal,
            entity="device",
            entity_id=device.id,
            site_id=site_id,
            field=field,
            before=was,
            after=after[field],
            note=body.note,
        )
        for field, was in before.items()
    ]
    if body.note and not any(recorded):
        raise body_error("note", "the patch changes nothing the note could explain")
    await db.flush()
    if leaving_service:
        # Last, after every row lock (device, then its gateway): the alarm lock comes after
        # row locks. An evaluation waiting on it re-reads the device and raises nothing.
        await lock_target(db, device.id)
        await clear_open(
            db, device_id=device.id, rule_keys=None, reason="not_in_service", now=datetime.now(UTC)
        )
    return await _device_out(db, device)


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a device")
async def delete_device(device_id: UUID, principal: WriteHierarchy, db: TenantDb) -> Response:
    device = await load_device(db, device_id, lock="update")
    now = datetime.now(UTC)
    deleted = await soft_delete_devices(db, Device.id == device.id, now)
    await deleted.clear_alarms(db, now)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
