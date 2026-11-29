"""The site status read behind the UI's table: devices with their liveness and the site's open
and shelved alarms, in one response.

Liveness comes from ``devices.liveness`` and alarm state, duration and zone from
``alarms.reads``, the same code the MCP tools use, so the table and the assistant agree.
"""

from collections import defaultdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import select

from sentrel.alarms import reads
from sentrel.alarms.models import UNCLEARED_STATUSES, Severity
from sentrel.alarms.reads import DisplayState
from sentrel.catalogue.models import DeviceType
from sentrel.changes.models import ChannelFlag
from sentrel.changes.schemas import FlagOut, flag_out
from sentrel.clock import server_now
from sentrel.devices.liveness import device_liveness
from sentrel.devices.models import Device
from sentrel.hierarchy.models import Zone
from sentrel.hierarchy.plan import PlanPoint
from sentrel.hierarchy.routes_sites import load_site
from sentrel.identity.deps import TenantDb, require
from sentrel.schemas import CamelModel

router = APIRouter(prefix="/sites", tags=["sites"])

DEVICE_CAP = 500


class Ref(CamelModel):
    id: UUID
    name: str


class SiteRef(Ref):
    timezone: str


class DeviceStatus(CamelModel):
    id: UUID
    name: str
    external_id: str
    zone: Ref | None
    type: str
    in_service: bool
    last_report_at: datetime | None
    seconds_since_last_report: int | None
    liveness: Literal["reporting", "silent", "unknown"]
    liveness_reason: str | None
    type_id: UUID
    plan: PlanPoint | None
    flags: list[FlagOut]
    interval_seconds: int | None
    threshold_seconds: int | None
    threshold_from: Literal["type", "interval", "vendor_feed"] | None
    consecutive_pull_failures: int | None


class AlarmStatus(CamelModel):
    id: UUID
    rule_key: str
    severity: Severity
    state: DisplayState
    raised_at: datetime
    open_for_seconds: int
    device: Ref | None
    zone: Ref | None
    last_value: object


class SiteStatus(CamelModel):
    server_now: datetime
    site: SiteRef
    devices: list[DeviceStatus]
    alarms: list[AlarmStatus]
    truncated: bool


@router.get(
    "/{site_id}/status",
    response_model=SiteStatus,
    dependencies=[
        Depends(require("hierarchy:read")),
        Depends(require("telemetry:read")),
        Depends(require("alarms:read")),
    ],
    summary="Read a site's devices with liveness, and its open and shelved alarms",
)
async def site_status(site_id: UUID, db: TenantDb) -> SiteStatus:
    site = await load_site(db, site_id)
    now = server_now()
    rows = (
        await db.execute(
            select(Device, DeviceType.name, Zone)
            .join(DeviceType, DeviceType.id == Device.device_type_id)
            .join(Zone, Zone.id == Device.zone_id)
            .where(
                Zone.site_id == site.id,
                Device.deleted_at.is_(None),
                Zone.deleted_at.is_(None),
            )
            .order_by(Zone.name, Device.name, Device.id)
            .limit(DEVICE_CAP + 1)
        )
    ).all()
    truncated = len(rows) > DEVICE_CAP
    rows = rows[:DEVICE_CAP]
    live = await device_liveness(db, [device.id for device, _, _ in rows], now)
    flags: dict[UUID, list[ChannelFlag]] = defaultdict(list)
    if rows:
        for flag in await db.scalars(
            select(ChannelFlag)
            .where(ChannelFlag.device_id.in_([device.id for device, _, _ in rows]))
            .order_by(ChannelFlag.channel_key)
        ):
            flags[flag.device_id].append(flag)
    devices = [
        DeviceStatus(
            id=device.id,
            name=device.name,
            external_id=device.external_id,
            zone=Ref(id=zone.id, name=zone.name),
            type=type_name,
            in_service=device.in_service,
            last_report_at=live[device.id].last_report_at,
            seconds_since_last_report=live[device.id].seconds_since,
            liveness=live[device.id].state,
            liveness_reason=live[device.id].reason,
            type_id=device.device_type_id,
            plan=None if device.plan is None else PlanPoint.model_validate(device.plan),
            flags=[flag_out(f) for f in flags[device.id]],
            interval_seconds=live[device.id].interval_seconds,
            threshold_seconds=live[device.id].threshold_seconds,
            threshold_from=live[device.id].threshold_from,
            consecutive_pull_failures=live[device.id].consecutive_pull_failures,
        )
        for device, type_name, zone in rows
    ]
    alarm_rows = await reads.all_matching(
        db, reads.Filters(statuses=UNCLEARED_STATUSES, site_id=site.id)
    )
    alarms = [
        AlarmStatus(
            id=row.Alarm.id,
            rule_key=row.Alarm.rule_key,
            severity=row.Alarm.severity,
            state=reads.display_state(row.Alarm.status),
            raised_at=row.Alarm.raised_at,
            open_for_seconds=reads.open_for_seconds(row.Alarm, now),
            device=None
            if row.Alarm.device_id is None
            else Ref(id=row.Alarm.device_id, name=row.device_name),
            zone=None if row.zone_id is None else Ref(id=row.zone_id, name=row.zone_name),
            last_value=row.Alarm.last_value,
        )
        for row in alarm_rows
    ]
    return SiteStatus(
        server_now=now,
        site=SiteRef(id=site.id, name=site.name, timezone=site.timezone),
        devices=devices,
        alarms=alarms,
        truncated=truncated,
    )
