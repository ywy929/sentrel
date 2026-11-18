"""Telemetry reads: latest per device, history per channel, and bulk latest."""

import base64
import binascii
from datetime import UTC, datetime, timedelta
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.catalogue.spec import DataType
from sentrel.devices.models import Channel, Device
from sentrel.devices.routes_devices import load_device
from sentrel.errors import BadRequest, NotFound
from sentrel.hierarchy.models import Site, Zone
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel, Page
from sentrel.telemetry.models import LatestRow, TelemetryRow
from sentrel.telemetry.values import Value, from_columns

device_router = APIRouter(prefix="/devices", tags=["telemetry"])
bulk_router = APIRouter(prefix="/telemetry", tags=["telemetry"])

ReadTelemetry = Annotated[Principal, Depends(require("telemetry:read"))]

MAX_RANGE = timedelta(days=31)
DEFAULT_LIMIT = 500
MAX_LIMIT = 1000
MAX_DEVICE_IDS = 100


class Reading(CamelModel):
    key: str
    data_type: DataType
    unit: str | None
    ts: datetime | None
    value: Value | None


class DeviceReadings(CamelModel):
    device_id: UUID
    readings: list[Reading]


class BulkLatest(CamelModel):
    items: list[DeviceReadings]
    missing: list[UUID]


class HistoryPoint(CamelModel):
    ts: datetime
    value: Value | None


def _invalid_cursor() -> BadRequest:
    return BadRequest("invalid_cursor", "The cursor is not valid")


def _encode_cursor(ts: datetime) -> str:
    return base64.urlsafe_b64encode(ts.isoformat().encode()).decode("ascii")


def _decode_cursor(cursor: str) -> datetime:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts = datetime.fromisoformat(raw)
        if ts.tzinfo is None:
            raise ValueError("naive timestamp")
        # Normalise here: an offset can push the instant outside datetime's range.
        return ts.astimezone(UTC)
    except (ValueError, OverflowError, binascii.Error):  # UnicodeError is a ValueError
        raise _invalid_cursor() from None


async def _readings(db: AsyncSession, device_ids: list[UUID]) -> dict[UUID, list[Reading]]:
    """Every current channel of each device, left-joined to its latest row, sorted by key
    codepoint (collation "C"), whatever the database collation."""
    stmt = (
        select(Channel, LatestRow)
        .outerjoin(
            LatestRow,
            (LatestRow.device_id == Channel.device_id) & (LatestRow.channel_key == Channel.key),
        )
        .where(Channel.device_id.in_(device_ids))
        .order_by(Channel.device_id, Channel.key.collate("C"))
    )
    out: dict[UUID, list[Reading]] = {d: [] for d in device_ids}
    for channel, latest in (await db.execute(stmt)).all():
        data_type = cast(DataType, channel.data_type)
        value = (
            None
            if latest is None
            else from_columns(latest.val_num, latest.val_bool, latest.val_str, data_type)
        )
        out[channel.device_id].append(
            Reading(
                key=channel.key,
                data_type=data_type,
                unit=channel.unit,
                ts=None if latest is None else latest.ts,
                value=value,
            )
        )
    return out


@device_router.get("/{device_id}/telemetry/latest", response_model=DeviceReadings)
async def device_latest(device_id: UUID, principal: ReadTelemetry, db: TenantDb) -> DeviceReadings:
    device = await load_device(db, device_id)
    return DeviceReadings(
        device_id=device.id, readings=(await _readings(db, [device.id]))[device.id]
    )


@device_router.get("/{device_id}/telemetry", response_model=Page[HistoryPoint])
async def device_history(
    device_id: UUID,
    principal: ReadTelemetry,
    db: TenantDb,
    key: Annotated[str, Query()],
    from_: Annotated[AwareDatetime, Query(alias="from")],
    to: Annotated[AwareDatetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[HistoryPoint]:
    device = await load_device(db, device_id)
    channel = (
        await db.scalars(select(Channel).where(Channel.device_id == device.id, Channel.key == key))
    ).one_or_none()
    if channel is None:
        raise NotFound("Channel not found")
    end = to if to is not None else datetime.now(UTC)
    if from_ >= end:
        raise BadRequest("invalid_range", "from must be before to")
    if end - from_ > MAX_RANGE:
        raise BadRequest("range_too_large", "The range may not exceed 31 days")
    stmt = select(TelemetryRow).where(
        TelemetryRow.device_id == device.id,
        TelemetryRow.channel_key == key,
        TelemetryRow.ts >= from_,
        TelemetryRow.ts < end,
    )
    if cursor is not None:
        stmt = stmt.where(TelemetryRow.ts > _decode_cursor(cursor))
    rows = list((await db.scalars(stmt.order_by(TelemetryRow.ts).limit(limit + 1))).all())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = _encode_cursor(rows[-1].ts)
    data_type = cast(DataType, channel.data_type)
    items = [
        HistoryPoint(ts=r.ts, value=from_columns(r.val_num, r.val_bool, r.val_str, data_type))
        for r in rows
    ]
    return Page[HistoryPoint](items=items, next_cursor=next_cursor)


@bulk_router.get("/latest", response_model=BulkLatest)
async def bulk_latest(
    principal: ReadTelemetry,
    db: TenantDb,
    device_ids: Annotated[
        list[UUID], Query(alias="deviceId", min_length=1, max_length=MAX_DEVICE_IDS)
    ],
) -> BulkLatest:
    ordered = list(dict.fromkeys(device_ids))
    live = set(
        await db.scalars(
            select(Device.id)
            .join(Zone, Zone.id == Device.zone_id)
            .join(Site, Site.id == Zone.site_id)
            .where(
                Device.id.in_(ordered),
                Device.deleted_at.is_(None),
                Zone.deleted_at.is_(None),
                Site.deleted_at.is_(None),
            )
        )
    )
    found = [d for d in ordered if d in live]
    readings = await _readings(db, found) if found else {}
    return BulkLatest(
        items=[DeviceReadings(device_id=d, readings=readings[d]) for d in found],
        missing=[d for d in ordered if d not in live],
    )
