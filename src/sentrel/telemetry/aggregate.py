"""Aggregated history: one numeric channel, per device, per local hour or day, for a whole site.

Buckets are cut in the site's zone with Postgres's three-argument ``date_trunc``: a day is local
midnight to local midnight (23 or 25 hours across a clock change), and an hour keeps its offset,
so the hour that happens twice when the clocks go back is two buckets, never one.

``growth`` is what a running total gained in each bucket: every step from one reading to the
next, the step into the bucket from the reading before it included. A drop is a reset, counted
from zero, so growth is never negative. Empty buckets are left out; nothing is written as zero.
"""

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.devices.models import Channel, Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.schemas import CamelModel

Bucket = Literal["hour", "day"]
Fn = Literal["avg", "sum", "growth"]

MAX_SPAN = timedelta(days=92)
MAX_BUCKETS = 1000
# Devices times buckets in one answer; beyond it the caller narrows the range or the devices.
MAX_POINTS = 50_000
STATEMENT_TIMEOUT = "15s"


class TooLarge(Exception):
    """An answer of more than ``MAX_POINTS`` points."""


NUMERIC = ("number", "integer")


class AggregatePoint(CamelModel):
    start: datetime
    value: float
    count: int


class AggregateSeries(CamelModel):
    device_id: UUID
    points: list[AggregatePoint]


class Aggregate(CamelModel):
    bucket: Bucket
    fn: Fn
    timezone: str
    series: list[AggregateSeries]


def range_problem(bucket: Bucket, start: datetime, end: datetime) -> str | None:
    """Why this range cannot be read, or None. The end is exclusive."""
    if start >= end:
        return "from must be before to"
    if end - start > MAX_SPAN:
        return f"the range is at most {MAX_SPAN.days} days"
    width = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    if (end - start) / width > MAX_BUCKETS:
        return f"the range is at most {MAX_BUCKETS} buckets"
    return None


_PLAIN = text(
    """
    SELECT t.device_id, date_trunc(:unit, t.ts, :tz) AS start, {fn}(t.val_num) AS value,
           count(*) AS count
    FROM telemetry t
    WHERE t.device_id = ANY(:ids) AND t.channel_key = :channel
      AND t.ts >= :start AND t.ts < :end AND t.val_num IS NOT NULL
    GROUP BY 1, 2
    ORDER BY 1, 2
    """
)

_GROWTH = text(
    """
    WITH inside AS (
        SELECT t.device_id, t.ts, t.val_num
        FROM telemetry t
        WHERE t.device_id = ANY(:ids) AND t.channel_key = :channel
          AND t.ts >= :start AND t.ts < :end AND t.val_num IS NOT NULL
    ),
    before AS (
        SELECT d.id AS device_id, p.ts, p.val_num
        FROM unnest(:ids) AS d(id)
        CROSS JOIN LATERAL (
            SELECT t.ts, t.val_num FROM telemetry t
            WHERE t.device_id = d.id AND t.channel_key = :channel
              AND t.ts < :start AND t.val_num IS NOT NULL
            ORDER BY t.ts DESC LIMIT 1
        ) p
    ),
    steps AS (
        SELECT device_id, ts, val_num,
               lag(val_num) OVER (PARTITION BY device_id ORDER BY ts) AS prev
        FROM (SELECT * FROM inside UNION ALL SELECT * FROM before) readings
    )
    SELECT device_id, date_trunc(:unit, ts, :tz) AS start,
           sum(CASE WHEN prev IS NULL THEN 0
                    WHEN val_num >= prev THEN val_num - prev
                    ELSE greatest(val_num, 0) END) AS value,
           count(*) AS count
    FROM steps
    WHERE ts >= :start
    GROUP BY 1, 2
    ORDER BY 1, 2
    """
)


async def aggregate(
    db: AsyncSession,
    site: Site,
    *,
    channel: str,
    bucket: Bucket,
    fn: Fn,
    start: datetime,
    end: datetime,
    zone_id: UUID | None = None,
    device_id: UUID | None = None,
) -> Aggregate:
    """The site's devices that carry ``channel`` as a number, each with its non-empty buckets."""
    devices = (
        select(Device.id)
        .join(Zone, Zone.id == Device.zone_id)
        .join(Channel, (Channel.device_id == Device.id) & (Channel.key == channel))
        .where(
            Zone.site_id == site.id,
            Zone.deleted_at.is_(None),
            Device.deleted_at.is_(None),
            Channel.data_type.in_(NUMERIC),
        )
        .order_by(Device.name, Device.id)
    )
    if zone_id is not None:
        devices = devices.where(Device.zone_id == zone_id)
    if device_id is not None:
        devices = devices.where(Device.id == device_id)
    ids = list((await db.execute(devices)).scalars())
    if not ids:
        return Aggregate(bucket=bucket, fn=fn, timezone=site.timezone, series=[])
    width = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    if len(ids) * ((end - start) / width) > MAX_POINTS:
        raise TooLarge
    await db.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))

    query = _GROWTH if fn == "growth" else text(_PLAIN.text.format(fn=fn))
    query = query.bindparams(bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True))))
    rows = await db.execute(
        query,
        {
            "ids": ids,
            "channel": channel,
            "unit": bucket,
            "tz": site.timezone,
            "start": start,
            "end": end,
        },
    )
    points: dict[UUID, list[AggregatePoint]] = {}
    for row in rows:
        points.setdefault(row.device_id, []).append(
            AggregatePoint(start=row.start, value=float(row.value), count=row.count)
        )
    return Aggregate(
        bucket=bucket,
        fn=fn,
        timezone=site.timezone,
        series=[AggregateSeries(device_id=i, points=points[i]) for i in ids if i in points],
    )
