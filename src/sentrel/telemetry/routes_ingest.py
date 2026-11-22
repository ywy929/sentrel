"""REST ingest lane: a service principal posts samples for one device."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from sentrel.alarms.thresholds import evaluate_device
from sentrel.devices.routes_devices import load_device
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel
from sentrel.telemetry.ingest import Dropped, Sample, ingest_samples
from sentrel.telemetry.schemas import DroppedOut, IngestBody

router = APIRouter(prefix="/devices", tags=["telemetry"])

WriteTelemetry = Annotated[Principal, Depends(require("telemetry:write"))]


class IngestOut(CamelModel):
    accepted: int
    duplicates: int
    dropped: list[DroppedOut]


def _dropped_out(d: Dropped) -> DroppedOut:
    return DroppedOut(ts=d.ts, key=d.key, reason=d.reason)


@router.post(
    "/{device_id}/telemetry",
    summary="Ingest readings for a device (service keys); bad readings are listed, not fatal",
)
async def post_telemetry(
    device_id: UUID, body: IngestBody, principal: WriteTelemetry, db: TenantDb
) -> IngestOut:
    # No telemetry read before ingest_samples: it ensures partitions on its own connection.
    device = await load_device(db, device_id)
    now = datetime.now(UTC)
    result = await ingest_samples(
        db,
        device=device,
        samples=[Sample(ts=s.ts, readings=s.readings) for s in body.samples],
        now=now,
    )
    # After the latest values are written, in this transaction; nothing stored, nothing to do.
    if result.accepted > 0:
        await evaluate_device(db, device=device, now=now)
    return IngestOut(
        accepted=result.accepted,
        duplicates=result.duplicates,
        dropped=[_dropped_out(d) for d in result.dropped],
    )
