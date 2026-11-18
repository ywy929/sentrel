"""REST ingest lane: a service principal posts samples for one device."""

from datetime import UTC, datetime
from typing import Annotated, Any, Self
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import AwareDatetime, Field, field_validator, model_validator

from sentrel.devices.routes_devices import load_device
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel
from sentrel.telemetry.ingest import Dropped, DropReason, Sample, ingest_samples

router = APIRouter(prefix="/devices", tags=["telemetry"])

WriteTelemetry = Annotated[Principal, Depends(require("telemetry:write"))]

MAX_READINGS_PER_REQUEST = 1000
MAX_KEY_LENGTH = 65
"""The longest channel key: two 32-character segments and a dot. Unknown keys are echoed
back under ``dropped``, so anything longer is refused rather than repeated."""


class SampleIn(CamelModel):
    ts: AwareDatetime
    # Values are arbitrary JSON; coercion and dropping belong to the ingest service.
    readings: dict[str, Any] = Field(min_length=1, max_length=100)

    @field_validator("readings")
    @classmethod
    def _bounded_keys(cls, readings: dict[str, Any]) -> dict[str, Any]:
        # Checked here rather than on the key type, whose error would echo the key in `loc`.
        if any(len(key) > MAX_KEY_LENGTH for key in readings):
            raise ValueError(f"reading keys may be at most {MAX_KEY_LENGTH} characters")
        return readings


class IngestBody(CamelModel):
    samples: list[SampleIn] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _total_readings(self) -> Self:
        if sum(len(s.readings) for s in self.samples) > MAX_READINGS_PER_REQUEST:
            raise ValueError(f"at most {MAX_READINGS_PER_REQUEST} readings per request")
        return self


class DroppedOut(CamelModel):
    ts: datetime
    key: str | None
    reason: DropReason


class IngestOut(CamelModel):
    accepted: int
    duplicates: int
    dropped: list[DroppedOut]


def _dropped_out(d: Dropped) -> DroppedOut:
    return DroppedOut(ts=d.ts, key=d.key, reason=d.reason)


@router.post("/{device_id}/telemetry")
async def post_telemetry(
    device_id: UUID, body: IngestBody, principal: WriteTelemetry, db: TenantDb
) -> IngestOut:
    # No telemetry read before ingest_samples: it ensures partitions on its own connection.
    device = await load_device(db, device_id)
    result = await ingest_samples(
        db,
        device=device,
        samples=[Sample(ts=s.ts, readings=s.readings) for s in body.samples],
        now=datetime.now(UTC),
    )
    return IngestOut(
        accepted=result.accepted,
        duplicates=result.duplicates,
        dropped=[_dropped_out(d) for d in result.dropped],
    )
