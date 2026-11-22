"""The reception log of one gateway, newest first."""

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime
from sqlalchemy import select, tuple_

from sentrel.cursors import decode_cursor, encode_cursor, invalid_cursor, utc_instant
from sentrel.devices.routes_gateways import load_gateway
from sentrel.errors import BadRequest
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel, Page
from sentrel.telemetry.receptions import ReceptionRow

router = APIRouter(prefix="/gateways", tags=["telemetry"])

ReadTelemetry = Annotated[Principal, Depends(require("telemetry:read"))]

MAX_RANGE = timedelta(days=31)
DEFAULT_RANGE = timedelta(hours=24)
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
MAX_MESSAGE_ID_LENGTH = 128


class ReceptionOut(CamelModel):
    received_at: datetime
    message_id: str
    device_id: UUID | None
    external_id: str
    payload_sha256: str
    payload_size: int
    rssi: int | None
    snr: float | None
    outcome: str
    reason: str | None
    detail: str | None
    accepted: int
    duplicates: int
    dropped_readings: dict[str, int]
    events_inserted: int
    events_ignored: int
    events_dropped: int


def _out(row: ReceptionRow) -> ReceptionOut:
    return ReceptionOut(
        received_at=row.received_at,
        message_id=row.message_id,
        device_id=row.device_id,
        external_id=row.external_id,
        payload_sha256=row.payload_sha256.hex(),
        payload_size=row.payload_size,
        rssi=row.rssi,
        snr=row.snr,
        outcome=row.outcome,
        reason=row.reason,
        detail=row.detail,
        accepted=row.accepted,
        duplicates=row.duplicates,
        dropped_readings=row.dropped_readings,
        events_inserted=row.events_inserted,
        events_ignored=row.events_ignored,
        events_dropped=row.events_dropped,
    )


def _encode(row: ReceptionRow) -> str:
    return encode_cursor(json.dumps([row.received_at.isoformat(), row.message_id]))


def _decode(cursor: str) -> tuple[datetime, str]:
    try:
        raw = json.loads(decode_cursor(cursor))
        if not (
            isinstance(raw, list)
            and len(raw) == 2
            and isinstance(raw[0], str)
            and isinstance(raw[1], str)
        ):
            raise ValueError("bad shape")
        message_id = raw[1]
        if not 1 <= len(message_id) <= MAX_MESSAGE_ID_LENGTH or "\x00" in message_id:
            raise ValueError("bad message id")
        message_id.encode("utf-8")  # a lone surrogate raises UnicodeEncodeError, a ValueError
        ts = datetime.fromisoformat(raw[0])
        if ts.tzinfo is None:
            raise ValueError("naive timestamp")
        return ts.astimezone(UTC), message_id
    except (ValueError, OverflowError, RecursionError):  # JSONDecodeError is a ValueError
        raise invalid_cursor() from None


@router.get(
    "/{gateway_id}/receptions",
    response_model=Page[ReceptionOut],
    summary="List a gateway's broker message receptions and their outcomes",
)
async def list_receptions(
    gateway_id: UUID,
    principal: ReadTelemetry,
    db: TenantDb,
    from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    to: Annotated[AwareDatetime | None, Query()] = None,
    device_id: Annotated[UUID | None, Query(alias="deviceId")] = None,
    outcome: Annotated[Literal["stored", "dropped"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ReceptionOut]:
    gateway = await load_gateway(db, gateway_id)
    end = utc_instant(to) if to is not None else datetime.now(UTC)
    try:
        start = utc_instant(from_) if from_ is not None else end - DEFAULT_RANGE
    except OverflowError:
        raise BadRequest("invalid_range", "to is too early") from None
    if start >= end:
        raise BadRequest("invalid_range", "from must be before to")
    if end - start > MAX_RANGE:
        raise BadRequest("range_too_large", "The range may not exceed 31 days")
    stmt = select(ReceptionRow).where(
        ReceptionRow.gateway_id == gateway.id,
        ReceptionRow.received_at >= start,
        ReceptionRow.received_at < end,
    )
    if device_id is not None:
        stmt = stmt.where(ReceptionRow.device_id == device_id)
    if outcome is not None:
        stmt = stmt.where(ReceptionRow.outcome == outcome)
    if cursor is not None:
        stmt = stmt.where(
            tuple_(ReceptionRow.received_at, ReceptionRow.message_id) < tuple_(*_decode(cursor))
        )
    stmt = stmt.order_by(ReceptionRow.received_at.desc(), ReceptionRow.message_id.desc())
    rows = list((await db.scalars(stmt.limit(limit + 1))).all())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = _encode(rows[-1])
    return Page[ReceptionOut](items=[_out(r) for r in rows], next_cursor=next_cursor)
