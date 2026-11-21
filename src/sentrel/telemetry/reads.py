"""Telemetry reads shared by the REST routes and the MCP tools: latest per device, bulk
latest, and history per channel. Validation failures are a ``ReadError``; each caller turns it
into its own reply."""

from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.catalogue.spec import DataType
from sentrel.cursors import decode_cursor, encode_cursor
from sentrel.devices.models import Channel, Device
from sentrel.devices.routes_devices import load_device
from sentrel.errors import NotFound
from sentrel.hierarchy.models import Site, Zone
from sentrel.schemas import CamelModel, Page
from sentrel.telemetry.models import LatestRow, TelemetryRow
from sentrel.telemetry.values import Value, from_columns

MAX_RANGE = timedelta(days=31)


class ReadError(Exception):
    """A read refused: ``code`` and ``message`` are the API's own; ``not_found`` marks a
    missing device or channel (a 404 on the routes) rather than a bad argument (a 400)."""

    def __init__(self, code: str, message: str, *, not_found: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.not_found = not_found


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


def _encode_cursor(ts: datetime) -> str:
    return encode_cursor(ts.isoformat())


def _decode_cursor(cursor: str) -> datetime:
    try:
        ts = datetime.fromisoformat(decode_cursor(cursor))
        if ts.tzinfo is None:
            raise ValueError("naive timestamp")
        # Normalise here: an offset can push the instant outside datetime's range.
        return ts.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ReadError("invalid_cursor", "The cursor is not valid") from None


def _utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ReadError("invalid_range", "The time is out of range") from None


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


async def _device(db: AsyncSession, device_id: UUID) -> Device:
    try:
        return await load_device(db, device_id)
    except NotFound:
        raise ReadError("not_found", "Device not found", not_found=True) from None


async def latest(db: AsyncSession, device_id: UUID) -> DeviceReadings:
    device = await _device(db, device_id)
    return DeviceReadings(
        device_id=device.id, readings=(await _readings(db, [device.id]))[device.id]
    )


async def bulk_latest(db: AsyncSession, device_ids: list[UUID]) -> BulkLatest:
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


async def history(
    db: AsyncSession,
    device_id: UUID,
    key: str,
    from_: datetime,
    to: datetime | None,
    limit: int,
    cursor: str | None,
) -> Page[HistoryPoint]:
    """``from_`` and ``to`` must be aware; ``to`` defaults to now."""
    device = await _device(db, device_id)
    channel = (
        await db.scalars(select(Channel).where(Channel.device_id == device.id, Channel.key == key))
    ).one_or_none()
    if channel is None:
        raise ReadError("channel_not_found", "Channel not found", not_found=True)
    end = _utc(to) if to is not None else datetime.now(UTC)
    from_ = _utc(from_)
    if from_ >= end:
        raise ReadError("invalid_range", "from must be before to")
    if end - from_ > MAX_RANGE:
        raise ReadError("range_too_large", "The range may not exceed 31 days")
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
