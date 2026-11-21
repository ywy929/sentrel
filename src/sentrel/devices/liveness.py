"""Whether devices are reporting, silent or unknown, by the alarm sweep's own rules.

``device_liveness`` reads a device's last report from the latest-value table and judges it with
the same helpers ``alarms.silence`` uses (``silence_threshold``, ``vendor_silence_threshold``,
``is_stale``, ``feed_down_reason``), in the same order as ``sweep_device``:

1. A device whose type sets neither an interval nor a threshold is ``unknown``.
2. A device out of service is ``unknown`` (the sweep skips it).
3. A device behind a vendor feed uses the longer vendor threshold; if its feed is down the
   sweep suppresses its silence, so it is ``unknown`` with the reason ``feed_down``.
4. Otherwise it is ``silent`` when overdue, ``reporting`` when not, and ``unknown`` when it has
   never reported.

``seconds_since`` is reported whenever a last report exists, whatever the state.

Not mirrored: the sweep also suppresses devices behind a silent *physical* gateway, which
needs the gateway's reception history; here such a device is judged on its own readings.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.silence import (
    feed_down_reason,
    is_stale,
    silence_threshold,
    vendor_silence_threshold,
)
from sentrel.catalogue.models import DeviceType
from sentrel.devices.models import Device, Gateway
from sentrel.telemetry.models import LatestRow
from sentrel.vendors.models import VendorIntegration

State = Literal["reporting", "silent", "unknown"]
Reason = Literal["out_of_service", "no_expected_interval", "never_reported", "feed_down"]


@dataclass(frozen=True)
class Liveness:
    last_report_at: datetime | None
    seconds_since: int | None
    state: State
    reason: Reason | None = None


def _judge(row: Any, last: datetime | None, now: datetime) -> tuple[State, Reason | None]:
    threshold = silence_threshold(
        row.reporting_interval_seconds,
        row.stale_after_seconds,
    )
    if threshold is None:
        return "unknown", "no_expected_interval"
    if not row.in_service:
        return "unknown", "out_of_service"
    threshold = vendor_silence_threshold(threshold, row.pull_interval_seconds)
    if row.gateway_kind == "vendor_cloud":
        down = feed_down_reason(
            integration_live=row.integration_deleted_at is None,
            enabled=bool(row.integration_enabled),
            status=row.integration_status or "",
            consecutive_failures=row.consecutive_pull_failures,
            last_attempt_at=row.last_pull_attempt_at,
            created_at=row.gateway_created_at,
            pull_interval=row.pull_interval_seconds or 0,
            now=now,
        )
        if down is not None:
            return "unknown", "feed_down"
    stale = is_stale(last, threshold, now)
    if stale is None:
        return "unknown", "never_reported"
    return ("silent" if stale else "reporting"), None


async def device_liveness(
    db: AsyncSession, device_ids: Collection[UUID], now: datetime
) -> dict[UUID, Liveness]:
    """The liveness of each of ``device_ids`` at ``now``; ids not found are left out."""
    if not device_ids:
        return {}
    last_report = (
        select(LatestRow.device_id, func.max(LatestRow.ts).label("last_report"))
        .where(LatestRow.device_id.in_(device_ids))
        .group_by(LatestRow.device_id)
        .subquery()
    )
    rows = await db.execute(
        select(
            Device.id,
            Device.in_service,
            DeviceType.reporting_interval_seconds,
            DeviceType.stale_after_seconds,
            Gateway.kind.label("gateway_kind"),
            Gateway.created_at.label("gateway_created_at"),
            Gateway.last_pull_attempt_at,
            Gateway.consecutive_pull_failures,
            VendorIntegration.deleted_at.label("integration_deleted_at"),
            VendorIntegration.enabled.label("integration_enabled"),
            VendorIntegration.status.label("integration_status"),
            VendorIntegration.pull_interval_seconds,
            last_report.c.last_report,
        )
        .join(DeviceType, DeviceType.id == Device.device_type_id)
        .join(Gateway, Gateway.id == Device.gateway_id)
        .outerjoin(
            VendorIntegration,
            (VendorIntegration.id == Gateway.integration_id) & (Gateway.kind == "vendor_cloud"),
        )
        .outerjoin(last_report, last_report.c.device_id == Device.id)
        .where(Device.id.in_(device_ids))
    )
    result: dict[UUID, Liveness] = {}
    for row in rows:
        last: datetime | None = row.last_report
        state, reason = _judge(row, last, now)
        seconds = max(0, int((now - last).total_seconds())) if last is not None else None
        result[row.id] = Liveness(last, seconds, state, reason)
    return result
