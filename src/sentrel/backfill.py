"""Backfill Eastgate's history: hourly readings for its probes and meters over up to 400 days,
so the console's month, year and report views have data on a fresh demo.

A day is generated and written at a time (memory stays bounded whatever the window), straight
into the telemetry table: past readings bypass ingest's age limit and leave the latest-value
table alone. Rows that exist are kept, so a second run writes nothing. The energy totals are the
simulator's own closed form, so the live readings continue the history without a step.
"""

import math
import zlib
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from sentrel import eastgate
from sentrel.db.session import system_session
from sentrel.devices.models import Channel, Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.simulator import (
    ENERGY_KEY,
    POWER_KEY,
    energy_at,
    mean_load_kw,
    number_base,
)
from sentrel.telemetry.models import TelemetryRow
from sentrel.telemetry.partitions import ensure_months, month_of, next_month

MAX_DAYS = 400
BATCH_HOURS = 24
INSERT_ROWS = 2000  # rows per statement, well inside Postgres's bind-parameter limit
TEMPERATURE_KEY = "air.temperature"

# (tenant id, device id, external id, channel keys to backfill, zone name)
BackfillDevice = tuple[UUID, UUID, str, Sequence[str], str]


class NotSeeded(RuntimeError):
    """Eastgate is not in the database."""


def _jitter(*parts: object) -> float:
    """A deterministic value in [-1, 1) for these parts."""
    return (zlib.crc32("|".join(map(str, parts)).encode("utf-8")) % 2000) / 1000 - 1


def _value(external_id: str, key: str, zone: str, at: datetime) -> float:  # noqa: ARG001
    if key == ENERGY_KEY:
        return round(energy_at(external_id, at), 2)
    if key == POWER_KEY:  # the hour's mean: the meter's own mean load
        return round(mean_load_kw(external_id) * 1000 + 50 * _jitter(external_id, at), 1)
    # The live simulator's model: the key's base, a little daily swing, inside its spread.
    daily = 0.15 * math.sin(2 * math.pi * at.hour / 24)
    return round(number_base(key) + daily + 0.1 * _jitter(external_id, at), 2)


def hourly_rows(
    devices: Sequence[BackfillDevice], start: datetime, end: datetime, now: datetime
) -> Iterator[list[dict[str, object]]]:
    """The rows from ``start`` to ``end`` (exclusive, on the hour), ``BATCH_HOURS`` at a time."""
    at = start
    while at < end:
        stop = min(at + timedelta(hours=BATCH_HOURS), end)
        batch: list[dict[str, object]] = []
        hour = at
        while hour < stop:
            for tenant_id, device_id, external_id, keys, zone in devices:
                for key in keys:
                    batch.append(
                        {
                            "tenant_id": tenant_id,
                            "device_id": device_id,
                            "channel_key": key,
                            "ts": hour,
                            "val_num": _value(external_id, key, zone, hour),
                            "received_at": now,
                        }
                    )
            hour += timedelta(hours=1)
        yield batch
        at = stop


async def _devices() -> list[BackfillDevice]:
    async with system_session() as s:
        site = (
            await s.scalars(
                select(Site).where(Site.slug == eastgate.SLUG, Site.deleted_at.is_(None))
            )
        ).first()
        if site is None:
            raise NotSeeded("Eastgate is not seeded; run `sentrel seed --eastgate` first")
        rows = (
            await s.execute(
                select(Device.tenant_id, Device.id, Device.external_id, Zone.name, Channel.key)
                .join(Zone, Zone.id == Device.zone_id)
                .join(Channel, Channel.device_id == Device.id)
                .where(Zone.site_id == site.id, Device.deleted_at.is_(None))
                .order_by(Device.external_id, Channel.key)
            )
        ).all()
    wanted: dict[UUID, tuple[UUID, str, list[str], str]] = {}
    for tenant_id, device_id, external_id, zone, key in rows:
        probe = "-rs-" in external_id and key == TEMPERATURE_KEY
        meter = external_id.endswith(("-meter", "-zmeter")) and key in (POWER_KEY, ENERGY_KEY)
        if probe or meter:
            wanted.setdefault(device_id, (tenant_id, external_id, [], zone))[2].append(key)
    return [(t, d, e, keys, z) for d, (t, e, keys, z) in wanted.items()]


def _months(start: date, end: date) -> set[date]:
    out: set[date] = set()
    month = month_of(start)
    while month <= end:
        out.add(month)
        month = next_month(month)
    return out


async def backfill_eastgate(days: int, now: datetime | None = None) -> int:
    """Write ``days`` of hourly history ending at the last whole hour; returns rows written."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be 1 to {MAX_DAYS}")
    now = now or datetime.now(UTC)
    end = now.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    devices = await _devices()
    await ensure_months(_months(start.date(), end.date()))
    written = 0
    for batch in hourly_rows(devices, start, end, now):
        async with system_session() as s:
            for i in range(0, len(batch), INSERT_ROWS):
                result = await s.execute(
                    insert(TelemetryRow).values(batch[i : i + INSERT_ROWS]).on_conflict_do_nothing()
                )
                written += max(result.rowcount or 0, 0)  # type: ignore[attr-defined]
    return written
