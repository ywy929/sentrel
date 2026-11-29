"""Device types: the catalogue of what a device reports."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import Field, TypeAdapter, field_validator, model_validator
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.rules import AlarmRuleSpec, validate_rules
from sentrel.alarms.thresholds import evaluate_device
from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import Channels, Label, Lead, check_lead
from sentrel.changes.record import record
from sentrel.control.spec import Commands
from sentrel.devices.channels import resync_channels
from sentrel.devices.models import Device
from sentrel.errors import AppError, Conflict, NotFound, body_error
from sentrel.identity.deps import TenantDb, require, tenant_id_of
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Description, Name, Note, Page
from sentrel.telemetry.decoders import DECODERS

router = APIRouter(prefix="/device-types", tags=["device types"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_NAME_UNIQUE = "uq_device_types_tenant_id_name_live"
_channels_adapter: TypeAdapter[Channels] = TypeAdapter(Channels)
_rules_adapter: TypeAdapter[list[AlarmRuleSpec]] = TypeAdapter(list[AlarmRuleSpec])
_commands_adapter: TypeAdapter[Commands] = TypeAdapter(Commands)

INT4_MAX = 2_147_483_647

StaleAfter = Annotated[int, Field(ge=10, le=INT4_MAX)]
"""How long a device may stay silent, in seconds: at least 10. The upper bound is the
column's (a 4-byte integer), not a product limit."""

Interval = Annotated[int, Field(ge=10, le=86400)]
"""Seconds between a device's reports, or how long it may stay silent: 10 to 86 400."""


def _check_silence(interval: int | None, stale_after: int | None) -> None:
    if interval is not None and stale_after is not None and stale_after < interval:
        raise ValueError("staleAfterSeconds must be at least reportingIntervalSeconds")


def _known_decoder(value: str) -> str:
    if value not in DECODERS:
        raise ValueError(f"unknown decoder; expected one of: {', '.join(sorted(DECODERS))}")
    return value


class DeviceTypeCreate(CamelModel):
    name: Name
    description: Description | None = None
    decoder: str = "passthrough"
    channels: Channels
    alarm_rules: list[AlarmRuleSpec] = []
    commands: Commands = []
    reporting_interval_seconds: Interval | None = None
    stale_after_seconds: StaleAfter | None = None
    kind: Label | None = None
    service: Label | None = None
    lead: Lead = []

    _decoder = field_validator("decoder")(_known_decoder)

    @model_validator(mode="after")
    def _rules_and_silence(self) -> Self:
        validate_rules(self.alarm_rules, self.channels)
        _check_silence(self.reporting_interval_seconds, self.stale_after_seconds)
        check_lead(self.lead, self.channels)
        return self


class DeviceTypeUpdate(CamelPatchModel):
    name: Name | None = None
    description: Description | None = None
    decoder: str | None = None
    channels: Channels | None = None
    alarm_rules: list[AlarmRuleSpec] | None = None
    commands: Commands | None = None
    reporting_interval_seconds: Interval | None = None
    stale_after_seconds: StaleAfter | None = None
    kind: Label | None = None
    service: Label | None = None
    lead: Lead | None = None
    # Why the thresholds changed; kept on the change rows the patch writes.
    note: Note | None = None

    @field_validator("decoder")
    @classmethod
    def _decoder(cls, value: str | None) -> str | None:
        return None if value is None else _known_decoder(value)

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set - {"note"}:
            raise ValueError("at least one field other than note is required")
        for field in ("name", "decoder", "channels", "alarm_rules", "commands", "lead"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class DeviceTypeOut(CamelModel):
    id: UUID
    name: str
    description: str | None
    decoder: str
    channels: Channels
    alarm_rules: list[AlarmRuleSpec]
    commands: Commands
    reporting_interval_seconds: int | None
    stale_after_seconds: int | None
    kind: str | None
    service: str | None
    lead: list[str]
    created_at: datetime
    updated_at: datetime


def _dump(channels: Channels) -> list[dict[str, object]]:
    return [c.model_dump(by_alias=True) for c in channels]


def _dump_rules(rules: list[AlarmRuleSpec]) -> list[dict[str, object]]:
    return [r.model_dump(by_alias=True) for r in rules]


def _dump_commands(commands: Commands) -> list[dict[str, object]]:
    return [c.model_dump(by_alias=True) for c in commands]


def _unprocessable(message: str, field: str) -> AppError:
    """The same 422 envelope request validation produces, for a check that needs the stored row."""
    return body_error(field, message)


def _out(device_type: DeviceType) -> DeviceTypeOut:
    return DeviceTypeOut(
        id=device_type.id,
        name=device_type.name,
        description=device_type.description,
        decoder=device_type.decoder,
        channels=_channels_adapter.validate_python(device_type.channels),
        alarm_rules=_rules_adapter.validate_python(device_type.alarm_rules),
        commands=_commands_adapter.validate_python(device_type.commands),
        reporting_interval_seconds=device_type.reporting_interval_seconds,
        stale_after_seconds=device_type.stale_after_seconds,
        kind=device_type.kind,
        service=device_type.service,
        lead=list(device_type.lead or []),
        created_at=device_type.created_at,
        updated_at=device_type.updated_at,
    )


async def load_device_type(
    db: AsyncSession, device_type_id: UUID, lock: Literal["share", "update"] | None = None
) -> DeviceType:
    """The live device type with this id in the caller's tenant, or NotFound.

    ``lock="share"`` is for creating a device of the type; ``lock="update"`` for deleting the
    type or changing its channels. The two conflict, so a device created while the channels
    change is built from one channel list or the other, never a mix.
    """
    stmt = select(DeviceType).where(
        DeviceType.id == device_type_id, DeviceType.deleted_at.is_(None)
    )
    if lock == "share":
        stmt = stmt.with_for_update(read=True)
    elif lock == "update":
        stmt = stmt.with_for_update()
    device_type = (await db.scalars(stmt)).one_or_none()
    if device_type is None:
        raise NotFound("Device type not found")
    return device_type


async def _flush(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        if _NAME_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("name_taken", "A device type with that name already exists") from None


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=DeviceTypeOut,
    summary="Create a device type: channels, decoder, alarm rules and commands",
)
async def create_device_type(
    body: DeviceTypeCreate, principal: WriteHierarchy, db: TenantDb
) -> DeviceTypeOut:
    tenant_id = tenant_id_of(principal)
    device_type = DeviceType(
        tenant_id=tenant_id,
        name=body.name,
        description=body.description,
        decoder=body.decoder,
        channels=_dump(body.channels),
        alarm_rules=_dump_rules(body.alarm_rules),
        commands=_dump_commands(body.commands),
        reporting_interval_seconds=body.reporting_interval_seconds,
        stale_after_seconds=body.stale_after_seconds,
        kind=body.kind,
        service=body.service,
        lead=list(body.lead),
    )
    db.add(device_type)
    await _flush(db)
    return _out(device_type)


@router.get("", response_model=Page[DeviceTypeOut], summary="List the tenant's device types")
async def list_device_types(
    principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[DeviceTypeOut]:
    stmt = select(DeviceType).where(
        DeviceType.tenant_id == principal.tenant_id, DeviceType.deleted_at.is_(None)
    )
    rows, next_cursor = await paginate(db, stmt, DeviceType, params)
    return Page[DeviceTypeOut](items=[_out(r) for r in rows], next_cursor=next_cursor)


@router.get("/{device_type_id}", response_model=DeviceTypeOut, summary="Read one device type")
async def get_device_type(
    device_type_id: UUID, principal: ReadHierarchy, db: TenantDb
) -> DeviceTypeOut:
    return _out(await load_device_type(db, device_type_id))


@router.patch(
    "/{device_type_id}",
    response_model=DeviceTypeOut,
    summary="Change a device type; its live devices follow",
)
async def update_device_type(
    device_type_id: UUID, body: DeviceTypeUpdate, principal: WriteHierarchy, db: TenantDb
) -> DeviceTypeOut:
    # Rules are checked against the channels this PATCH leaves behind, so the stored rules are
    # re-checked when only the channels change; the channels are read under the lock for that.
    # The silence pair is checked the same way (staleAfter >= interval, one field against the
    # stored other), so a PATCH of either takes the lock too: two such PATCHes queue on the row
    # and the second checks what the first committed.
    rules_change = body.channels is not None or body.alarm_rules is not None
    lead_change = body.channels is not None or body.lead is not None
    silence_change = bool(
        {"reporting_interval_seconds", "stale_after_seconds"} & body.model_fields_set
    )
    lock: Literal["update"] | None = (
        "update" if rules_change or silence_change or lead_change else None
    )
    device_type = await load_device_type(db, device_type_id, lock=lock)
    channels = body.channels or _channels_adapter.validate_python(device_type.channels)
    rules = (
        body.alarm_rules
        if body.alarm_rules is not None
        else _rules_adapter.validate_python(device_type.alarm_rules)
    )
    if rules_change:
        try:
            validate_rules(rules, channels)
        except ValueError as exc:
            raise _unprocessable(str(exc), "alarmRules") from None
    lead = body.lead if body.lead is not None else list(device_type.lead or [])
    if lead_change:
        try:
            check_lead(lead, channels)
        except ValueError as exc:
            raise _unprocessable(str(exc), "lead") from None
    interval = (
        body.reporting_interval_seconds
        if "reporting_interval_seconds" in body.model_fields_set
        else device_type.reporting_interval_seconds
    )
    stale_after = (
        body.stale_after_seconds
        if "stale_after_seconds" in body.model_fields_set
        else device_type.stale_after_seconds
    )
    try:
        _check_silence(interval, stale_after)
    except ValueError as exc:
        raise _unprocessable(str(exc), "staleAfterSeconds") from None
    if body.name is not None:
        device_type.name = body.name
    if "description" in body.model_fields_set:
        device_type.description = body.description
    if body.decoder is not None:
        device_type.decoder = body.decoder
    if body.channels is not None:
        device_type.channels = _dump(body.channels)
    if body.alarm_rules is not None:
        device_type.alarm_rules = _dump_rules(body.alarm_rules)
    if body.commands is not None:
        device_type.commands = _dump_commands(body.commands)
    if "kind" in body.model_fields_set:
        device_type.kind = body.kind
    if "service" in body.model_fields_set:
        device_type.service = body.service
    device_type.lead = lead
    recorded = []
    for field, was, now in (
        ("reportingIntervalSeconds", device_type.reporting_interval_seconds, interval),
        ("staleAfterSeconds", device_type.stale_after_seconds, stale_after),
    ):
        recorded.append(
            record(
                db,
                principal,
                entity="device_type",
                entity_id=device_type.id,
                site_id=None,
                field=field,
                before=was,
                after=now,
                note=body.note,
            )
        )
    if body.note and not any(recorded):
        raise _unprocessable("the patch changes nothing the note could explain", "note")
    device_type.reporting_interval_seconds = interval
    device_type.stale_after_seconds = stale_after
    await _flush(db)
    if body.channels is not None:
        await resync_channels(db, device_type.id, body.channels)
    if rules_change:
        await _reevaluate(db, device_type.id)
    return _out(device_type)


async def _reevaluate(db: AsyncSession, device_type_id: UUID) -> None:
    """Evaluate every live, in-service device of the type against the rules and channels this
    PATCH leaves behind, so a changed threshold or a removed rule takes effect at once.

    The type row is held ``FOR UPDATE`` (a row lock), then each device's alarm lock is taken
    in ascending id order: the store's order, row locks before target locks.
    """
    devices = await db.scalars(
        select(Device)
        .where(
            Device.device_type_id == device_type_id,
            Device.deleted_at.is_(None),
            Device.in_service.is_(True),
        )
        .order_by(Device.id)
    )
    now = datetime.now(UTC)
    for device in devices.all():
        await evaluate_device(db, device=device, now=now)


@router.delete(
    "/{device_type_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a device type with no live devices",
)
async def delete_device_type(
    device_type_id: UUID, principal: WriteHierarchy, db: TenantDb
) -> Response:
    device_type = await load_device_type(db, device_type_id, lock="update")
    in_use = await db.scalar(
        select(exists().where(Device.device_type_id == device_type.id, Device.deleted_at.is_(None)))
    )
    if in_use:
        raise Conflict("type_in_use", "Devices of this type still exist")
    device_type.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
