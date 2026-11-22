"""Telemetry reads: latest per device, history per channel, and bulk latest."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from sentrel.errors import BadRequest, NotFound
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.schemas import Page
from sentrel.telemetry import reads
from sentrel.telemetry.reads import BulkLatest, DeviceReadings, HistoryPoint, ReadError

device_router = APIRouter(prefix="/devices", tags=["telemetry"])
bulk_router = APIRouter(prefix="/telemetry", tags=["telemetry"])

ReadTelemetry = Annotated[Principal, Depends(require("telemetry:read"))]

DEFAULT_LIMIT = 500
MAX_LIMIT = 1000
MAX_DEVICE_IDS = 100


def _http(error: ReadError) -> NotFound | BadRequest:
    if error.not_found:
        return NotFound(error.message)
    return BadRequest(error.code, error.message)


@device_router.get(
    "/{device_id}/telemetry/latest",
    response_model=DeviceReadings,
    summary="Read the latest value of each of a device's channels",
)
async def device_latest(device_id: UUID, principal: ReadTelemetry, db: TenantDb) -> DeviceReadings:
    try:
        return await reads.latest(db, device_id)
    except ReadError as error:
        raise _http(error) from None


@device_router.get(
    "/{device_id}/telemetry",
    response_model=Page[HistoryPoint],
    summary="List one channel's readings over a time range, paginated",
)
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
    try:
        return await reads.history(db, device_id, key, from_, to, limit, cursor)
    except ReadError as error:
        raise _http(error) from None


@bulk_router.get(
    "/latest",
    response_model=BulkLatest,
    summary="Read the latest values for up to 100 devices at once",
)
async def bulk_latest(
    principal: ReadTelemetry,
    db: TenantDb,
    device_ids: Annotated[
        list[UUID], Query(alias="deviceId", min_length=1, max_length=MAX_DEVICE_IDS)
    ],
) -> BulkLatest:
    return await reads.bulk_latest(db, device_ids)
