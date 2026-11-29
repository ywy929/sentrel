"""A device type's observed reporting cadence, with a preview of a proposed threshold.

The gaps are between one device's consecutive reading times (any channel) over the last
``days``, pooled across the type's live in-service devices: the median says what the devices
actually do, the 95th percentile how long a healthy one can be quiet. The grading compares each
device's last report with the type's own threshold (``staleAfter``, else three intervals) and,
given ``proposedStaleAfter``, with that: it previews the type setting, so it leaves out the
vendor feed's wider threshold and the sweep's gateway suppression.
"""

from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import bindparam, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from sentrel.alarms.silence import silence_threshold
from sentrel.catalogue.routes_device_types import load_device_type
from sentrel.clock import server_now
from sentrel.devices.models import Device
from sentrel.identity.deps import TenantDb, require
from sentrel.schemas import CamelModel
from sentrel.telemetry.models import LatestRow

router = APIRouter(prefix="/device-types", tags=["device-types"])

MAX_DAYS = 30
MAX_THRESHOLD = 7 * 86_400


class Grading(CamelModel):
    reporting: int | None
    overdue: int | None
    never_reported: int


class CurrentGrading(Grading):
    interval_seconds: int | None
    stale_after_seconds: int | None
    threshold_seconds: int | None


class ProposedGrading(Grading):
    stale_after_seconds: int


class Cadence(CamelModel):
    days: int
    devices: int
    median_gap_seconds: int | None
    p95_gap_seconds: int | None
    current: CurrentGrading
    proposed: ProposedGrading | None


_GAPS = text(
    """
    WITH times AS (
        SELECT DISTINCT device_id, ts FROM telemetry
        WHERE device_id = ANY(:ids) AND ts >= :since
          -- received as it happened: a backfill or a late batch says nothing about cadence
          AND received_at - ts < interval '1 hour'
    ),
    gaps AS (
        SELECT extract(epoch FROM ts - lag(ts) OVER (PARTITION BY device_id ORDER BY ts)) AS gap
        FROM times
    )
    SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY gap) AS median,
           percentile_disc(0.95) WITHIN GROUP (ORDER BY gap) AS p95
    FROM gaps WHERE gap IS NOT NULL
    """
).bindparams(bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True))))


def _grade(ages: list[float | None], threshold: int | None) -> tuple[int | None, int | None, int]:
    never = sum(1 for age in ages if age is None)
    if threshold is None:
        return None, None, never
    overdue = sum(1 for age in ages if age is not None and age > threshold)
    return len(ages) - never - overdue, overdue, never


@router.get(
    "/{device_type_id}/cadence",
    response_model=Cadence,
    dependencies=[Depends(require("hierarchy:read")), Depends(require("telemetry:read"))],
    summary="Report a device type's observed reporting gaps and how a threshold would grade it",
)
async def type_cadence(
    device_type_id: UUID,
    db: TenantDb,
    days: Annotated[int, Query(ge=1, le=MAX_DAYS)] = 7,
    proposed_stale_after: Annotated[
        int | None, Query(alias="proposedStaleAfter", ge=1, le=MAX_THRESHOLD)
    ] = None,
) -> Cadence:
    device_type = await load_device_type(db, device_type_id)
    now = server_now()
    ids = list(
        await db.scalars(
            select(Device.id).where(
                Device.device_type_id == device_type.id,
                Device.deleted_at.is_(None),
                Device.in_service.is_(True),
            )
        )
    )
    median = p95 = None
    last: dict[UUID, object] = {}
    if ids:
        row = (await db.execute(_GAPS, {"ids": ids, "since": now - timedelta(days=days)})).one()
        median = None if row.median is None else round(row.median)
        p95 = None if row.p95 is None else round(row.p95)
        last = dict(
            (
                await db.execute(
                    select(LatestRow.device_id, func.max(LatestRow.ts))
                    .where(LatestRow.device_id.in_(ids))
                    .group_by(LatestRow.device_id)
                )
            ).all()
        )
    ages = [
        None if last.get(i) is None else (now - last[i]).total_seconds()  # type: ignore[operator]
        for i in ids
    ]
    interval, stale_after = device_type.reporting_interval_seconds, device_type.stale_after_seconds
    threshold = silence_threshold(interval, stale_after)
    reporting, overdue, never = _grade(ages, threshold)
    proposed = None
    if proposed_stale_after is not None:
        p_reporting, p_overdue, p_never = _grade(ages, proposed_stale_after)
        proposed = ProposedGrading(
            stale_after_seconds=proposed_stale_after,
            reporting=p_reporting,
            overdue=p_overdue,
            never_reported=p_never,
        )
    return Cadence(
        days=days,
        devices=len(ids),
        median_gap_seconds=median,
        p95_gap_seconds=p95,
        current=CurrentGrading(
            interval_seconds=interval,
            stale_after_seconds=stale_after,
            threshold_seconds=threshold,
            reporting=reporting,
            overdue=overdue,
            never_reported=never,
        ),
        proposed=proposed,
    )
