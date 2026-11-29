"""The aggregated history read behind the console's charts, energy view and reports."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from sentrel.errors import ValidationFailed
from sentrel.hierarchy.routes_sites import load_site
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.telemetry.aggregate import Aggregate, Bucket, Fn, aggregate, range_problem

router = APIRouter(prefix="/sites", tags=["telemetry"])

ReadTelemetry = Annotated[Principal, Depends(require("telemetry:read"))]


@router.get(
    "/{site_id}/telemetry/aggregate",
    response_model=Aggregate,
    summary="Read one channel aggregated per device per local hour or day across a site",
)
async def site_aggregate(
    site_id: UUID,
    principal: ReadTelemetry,
    db: TenantDb,
    channel: Annotated[str, Query(min_length=1, max_length=200)],
    bucket: Annotated[Bucket, Query()],
    fn: Annotated[Fn, Query()],
    from_: Annotated[AwareDatetime, Query(alias="from")],
    to: Annotated[AwareDatetime, Query()],
    zone_id: Annotated[UUID | None, Query(alias="zoneId")] = None,
    device_id: Annotated[UUID | None, Query(alias="deviceId")] = None,
) -> Aggregate:
    problem = range_problem(bucket, from_, to)
    if problem:
        raise ValidationFailed([{"type": "value_error", "loc": ["query", "from"], "msg": problem}])
    site = await load_site(db, site_id)
    return await aggregate(
        db,
        site,
        channel=channel,
        bucket=bucket,
        fn=fn,
        start=from_,
        end=to,
        zone_id=zone_id,
        device_id=device_id,
    )
