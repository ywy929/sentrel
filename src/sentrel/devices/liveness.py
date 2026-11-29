"""Whether devices are reporting, silent or unknown, by the alarm sweep's own rules.

``device_liveness`` reads a device's last report from the latest-value table and judges it with
the same helpers ``alarms.silence`` uses (``silence_threshold``, ``vendor_silence_threshold``,
``is_stale``, ``feed_down_reason``), in the same order as ``sweep_device``:

1. A device whose type sets neither an interval nor a threshold is ``unknown``.
2. A device out of service is ``unknown`` (the sweep skips it).
3. A device behind a vendor feed uses the longer vendor threshold; if its feed is down the
   sweep suppresses its silence, so it is ``unknown`` with the reason ``feed_down``.
4. A device behind a physical gateway the sweep finds silent (nothing received for the
   smallest silence threshold among the gateway's live in-service devices) is ``unknown`` with
   the reason ``gateway_silent``: the sweep suppresses it.
5. Otherwise it is ``silent`` when overdue, ``reporting`` when not, and ``unknown`` when it has
   never reported.

``seconds_since`` is reported whenever a last report exists, whatever the state.

Not mirrored: the sweep's "uncertain gateway" branch (a gateway whose own evaluation failed and
that has an open alarm), which is a transient failure state rather than a reading of the data.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.silence import (
    THRESHOLD_SQL,
    feed_down_reason,
    is_stale,
    silence_threshold,
    vendor_silence_threshold,
)
from sentrel.catalogue.models import DeviceType
from sentrel.devices.models import Device, Gateway
from sentrel.telemetry.models import LatestRow
from sentrel.telemetry.receptions import ReceptionRow
from sentrel.vendors.models import VendorIntegration

State = Literal["reporting", "silent", "unknown"]
# Where the threshold in force came from: the type's staleAfter, three of its intervals, or a
# vendor feed's pull interval widening either.
ThresholdFrom = Literal["type", "interval", "vendor_feed"]
Reason = Literal[
    "out_of_service", "no_expected_interval", "never_reported", "feed_down", "gateway_silent"
]


@dataclass(frozen=True)
class Liveness:
    last_report_at: datetime | None
    seconds_since: int | None
    state: State
    reason: Reason | None = None
    interval_seconds: int | None = None
    threshold_seconds: int | None = None
    threshold_from: ThresholdFrom | None = None
    # A vendor feed's pulls that failed in a row, for the triage line; None off a vendor feed.
    consecutive_pull_failures: int | None = None


def threshold_in_force(row: Any) -> tuple[int | None, ThresholdFrom | None]:
    """The silence threshold the sweep applies to this device, and where it came from."""
    base = silence_threshold(row.reporting_interval_seconds, row.stale_after_seconds)
    if base is None:
        return None, None
    source: ThresholdFrom = "type" if row.stale_after_seconds is not None else "interval"
    widened = vendor_silence_threshold(base, row.pull_interval_seconds)
    return widened, ("vendor_feed" if widened > base else source)


def _judge(
    row: Any, last: datetime | None, gateway_silent: bool, now: datetime
) -> tuple[State, Reason | None]:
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
            # A vendor gateway with no integration row at all is as good as a deleted one.
            integration_live=row.integration_id is not None and row.integration_deleted_at is None,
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
    if gateway_silent:
        return "unknown", "gateway_silent"
    stale = is_stale(last, threshold, now)
    if stale is None:
        return "unknown", "never_reported"
    return ("silent" if stale else "reporting"), None


async def _silent_physical_gateways(
    db: AsyncSession, gateway_ids: set[UUID], now: datetime
) -> set[UUID]:
    """The live physical gateways ``sweep_gateway`` would find silent: the last reception is
    older than the smallest silence threshold among the gateway's live in-service devices."""
    if not gateway_ids:
        return set()
    heard = {
        gateway_id: last
        for gateway_id, last in await db.execute(
            select(ReceptionRow.gateway_id, func.max(ReceptionRow.received_at))
            .where(ReceptionRow.gateway_id.in_(gateway_ids))
            .group_by(ReceptionRow.gateway_id)
        )
    }
    thresholds = (
        await db.execute(
            select(Device.gateway_id, func.min(THRESHOLD_SQL))
            .join(DeviceType, DeviceType.id == Device.device_type_id)
            .where(
                Device.gateway_id.in_(gateway_ids),
                Device.deleted_at.is_(None),
                Device.in_service.is_(True),
            )
            .group_by(Device.gateway_id)
        )
    ).all()
    return {
        gateway_id
        for gateway_id, threshold in thresholds
        if is_stale(heard.get(gateway_id), threshold, now)
    }


async def device_liveness(
    db: AsyncSession, device_ids: Collection[UUID] | Select[UUID], now: datetime
) -> dict[UUID, Liveness]:
    """The liveness of each of ``device_ids`` at ``now``; ids not found are left out.

    ``device_ids`` is a collection or a select of ids (which keeps a large site's ids out of the
    statement's bind parameters)."""
    if not isinstance(device_ids, Select) and not device_ids:
        return {}
    last_report = (
        select(LatestRow.device_id, func.max(LatestRow.ts).label("last_report"))
        .where(LatestRow.device_id.in_(device_ids))
        .group_by(LatestRow.device_id)
        .subquery()
    )
    result_rows = await db.execute(
        select(
            Device.id,
            Device.in_service,
            Device.gateway_id,
            DeviceType.reporting_interval_seconds,
            DeviceType.stale_after_seconds,
            Gateway.kind.label("gateway_kind"),
            Gateway.deleted_at.label("gateway_deleted_at"),
            Gateway.created_at.label("gateway_created_at"),
            Gateway.last_pull_attempt_at,
            Gateway.consecutive_pull_failures,
            VendorIntegration.id.label("integration_id"),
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
    rows = list(result_rows)
    silent_gateways = await _silent_physical_gateways(
        db,
        {
            r.gateway_id
            for r in rows
            if r.gateway_kind == "physical" and r.gateway_deleted_at is None
        },
        now,
    )
    result: dict[UUID, Liveness] = {}
    for row in rows:
        last: datetime | None = row.last_report
        state, reason = _judge(row, last, row.gateway_id in silent_gateways, now)
        seconds = max(0, int((now - last).total_seconds())) if last is not None else None
        threshold, source = threshold_in_force(row)
        result[row.id] = Liveness(
            last,
            seconds,
            state,
            reason,
            interval_seconds=row.reporting_interval_seconds,
            threshold_seconds=threshold,
            threshold_from=source,
            consecutive_pull_failures=(
                row.consecutive_pull_failures if row.gateway_kind == "vendor_cloud" else None
            ),
        )
    return result
