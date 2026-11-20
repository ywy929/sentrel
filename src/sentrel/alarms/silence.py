"""The silence sweep: shelf expiry, gateway silence, device silence, for one tenant.

The scheduler calls ``POST /internal/alarms/sweep`` every minute; the route runs
``sweep_tenant`` for each live tenant with the server's time. Tests pass ``now`` directly.

**One short transaction per target.** Each expired shelf, each gateway and each device is
handled in its own ``tenant_session``: one bad row is logged and counted as ``errored`` and
neither blocks nor rolls back the rest, and no transaction ever holds more than one target's
alarm lock. That last point is what keeps the sweep out of lock cycles with itself and with
ingest: the store's ``raise_or_touch`` and ``clear_open`` take ``lock_target`` themselves,
so a transaction that touched several targets would have to call ``lock_targets`` with all
of them first (sorted). Keep it to one target per transaction.

**Lock order, per target.**

- *Expired shelf:* the alarm row ``FOR UPDATE SKIP LOCKED`` and nothing else. A row a person
  is working on right now is skipped and picked up by the next sweep. No target lock is
  taken, as for the people-facing transitions.
- *Gateway:* the gateway row ``FOR SHARE`` (which is also the liveness check: a delete
  holds it ``FOR NO KEY UPDATE`` and cannot commit under us), then the gateway's alarm lock,
  then plain reads (last heard, threshold) and the alarm write, whose foreign key takes
  ``FOR KEY SHARE`` on the gateway and nothing stronger.
- *Device:* the device's alarm lock first, then a plain re-read of the device (deleted, in
  service, its type's silence settings), then plain reads and the alarm write (``FOR KEY
  SHARE`` on the device through the foreign key). As in threshold evaluation, a delete or a
  take-out-of-service that committed while we waited for the lock has already cleared the
  device's alarms, and the re-read sees it and raises nothing.

Both orders follow the store's rule: row locks on devices/gateways before the target lock,
nothing stronger than ``FOR KEY SHARE`` after it.

**Targets that stop being evaluable.** A device whose type lost its silence settings, and a
gateway left with no live, in-service device that has a threshold, have their open silence
alarm (shelved ones too) cleared with reason ``rule_removed``: there is no rule left that
could ever clear it as ``recovered``. A gateway that has a threshold but no reception in the
retention window is still left as it is.

**Suppression.** Gateways are swept before devices. A device whose gateway this sweep found
silent is counted as ``suppressed`` and its silence alarm is left exactly as it is (not
raised, touched or cleared). If a gateway's own evaluation failed, its devices are
suppressed while it has an open ``gateway_silence`` alarm, so a failure keeps the last known
state rather than letting a silent gateway's devices raise.
"""

import logging
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import exists, func, or_, select

from sentrel.alarms import store
from sentrel.alarms.models import Alarm
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import tenant_session
from sentrel.devices.models import Device, Gateway
from sentrel.telemetry.models import LatestRow
from sentrel.telemetry.receptions import ReceptionRow

logger = logging.getLogger("sentrel.alarms.silence")

SILENCE = "silence"
GATEWAY_SILENCE = "gateway_silence"
SEVERITY = "major"
INTERVALS_BEFORE_STALE = 3

Result = Literal["raised", "touched", "fresh", "skipped", "suppressed"]


@dataclass
class SweepCounts:
    """What a sweep did. ``raised``/``touched``/``cleared`` count alarms (gateway and device);
    ``ok`` counts targets found fresh; ``skipped`` counts targets not evaluated (never
    reported or heard, no threshold, not in service, gone); ``errored`` counts failures."""

    gateways_silent: int = 0
    raised: int = 0
    touched: int = 0
    cleared: int = 0
    suppressed: int = 0
    ok: int = 0
    skipped: int = 0
    unshelved: int = 0
    errored: int = 0

    def add(self, other: "SweepCounts") -> None:
        for f in fields(self):
            setattr(self, f.name, getattr(self, f.name) + getattr(other, f.name))


@dataclass(frozen=True)
class TargetOutcome:
    result: Result
    cleared: int = 0


# ---- pure helpers ---------------------------------------------------------------------


def silence_threshold(interval: int | None, stale_after: int | None) -> int | None:
    """Seconds of silence before a device is stale: ``stale_after``, else three reporting
    intervals, else ``None`` (never alarmed)."""
    if stale_after is not None:
        return stale_after
    if interval is not None:
        return INTERVALS_BEFORE_STALE * interval
    return None


def is_stale(last: datetime | None, threshold: int | None, now: datetime) -> bool | None:
    """Whether more than ``threshold`` seconds passed since ``last``; ``None`` is unknown
    (never seen, or no threshold)."""
    if last is None or threshold is None:
        return None
    return now - last > timedelta(seconds=threshold)


# The same rule as silence_threshold, in SQL, for the smallest threshold behind a gateway.
_THRESHOLD_SQL = func.coalesce(
    DeviceType.stale_after_seconds,
    DeviceType.reporting_interval_seconds * INTERVALS_BEFORE_STALE,
)


# ---- per-target steps (each its own transaction) --------------------------------------


async def expire_shelf(tenant_id: UUID, alarm_id: UUID, *, now: datetime) -> bool:
    """Return one alarm whose shelf has run out to its prior status; whether it did."""
    async with tenant_session(tenant_id) as db:
        alarm = (
            await db.scalars(
                select(Alarm)
                .where(
                    Alarm.id == alarm_id,
                    Alarm.status == "shelved",
                    Alarm.shelved_until <= now,
                )
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if alarm is None:
            return False
        store.unshelve(alarm)
        await db.flush()
        return True


async def sweep_gateway(tenant_id: UUID, gateway_id: UUID, *, now: datetime) -> TargetOutcome:
    """Raise, touch or clear one physical gateway's ``gateway_silence`` alarm."""
    async with tenant_session(tenant_id) as db:
        live = await db.scalar(
            select(Gateway.id)
            .where(
                Gateway.id == gateway_id,
                Gateway.deleted_at.is_(None),
                Gateway.kind == "physical",
            )
            .with_for_update(read=True)
        )
        if live is None:
            return TargetOutcome("skipped")
        await store.lock_target(db, gateway_id)
        last_heard = await db.scalar(
            select(func.max(ReceptionRow.received_at)).where(ReceptionRow.gateway_id == gateway_id)
        )
        threshold = await db.scalar(
            select(func.min(_THRESHOLD_SQL))
            .select_from(Device)
            .join(DeviceType, DeviceType.id == Device.device_type_id)
            .where(
                Device.gateway_id == gateway_id,
                Device.deleted_at.is_(None),
                Device.in_service.is_(True),
            )
        )
        if threshold is None:
            # No device behind it has a threshold any more: an open alarm has lost its rule.
            cleared = await store.clear_open(
                db,
                gateway_id=gateway_id,
                rule_keys=[GATEWAY_SILENCE],
                reason="rule_removed",
                now=now,
            )
            return TargetOutcome("skipped", cleared)
        stale = is_stale(last_heard, threshold, now)
        if stale is None:
            return TargetOutcome("skipped")
        if stale:
            assert last_heard is not None
            value: dict[str, Any] = {
                "lastHeard": last_heard.isoformat(),
                "thresholdSeconds": threshold,
            }
            result = await store.raise_or_touch(
                db,
                tenant_id=tenant_id,
                gateway_id=gateway_id,
                rule_key=GATEWAY_SILENCE,
                kind=GATEWAY_SILENCE,
                severity=SEVERITY,
                condition=None,
                value=value,
                now=now,
            )
            return TargetOutcome(result)
        cleared = await store.clear_open(
            db, gateway_id=gateway_id, rule_keys=[GATEWAY_SILENCE], reason="recovered", now=now
        )
        return TargetOutcome("fresh", cleared)


async def sweep_device(
    tenant_id: UUID,
    device_id: UUID,
    *,
    silent_gateways: frozenset[UUID],
    uncertain_gateways: frozenset[UUID],
    now: datetime,
) -> TargetOutcome:
    """Raise, touch or clear one device's ``silence`` alarm, unless its gateway is silent."""
    async with tenant_session(tenant_id) as db:
        await store.lock_target(db, device_id)
        row = (
            await db.execute(
                select(
                    Device.deleted_at,
                    Device.in_service,
                    Device.gateway_id,
                    DeviceType.reporting_interval_seconds,
                    DeviceType.stale_after_seconds,
                )
                .join(DeviceType, DeviceType.id == Device.device_type_id)
                .where(Device.id == device_id)
            )
        ).one_or_none()
        if row is None or row.deleted_at is not None:
            return TargetOutcome("skipped")
        threshold = silence_threshold(row.reporting_interval_seconds, row.stale_after_seconds)
        if threshold is None:
            # The type lost its silence settings: an open alarm (shelved too) lost its rule.
            cleared = await store.clear_open(
                db, device_id=device_id, rule_keys=[SILENCE], reason="rule_removed", now=now
            )
            return TargetOutcome("skipped", cleared)
        if not row.in_service:
            return TargetOutcome("skipped")
        if row.gateway_id in silent_gateways:
            return TargetOutcome("suppressed")
        if row.gateway_id in uncertain_gateways:
            gateway_alarm = await db.scalar(
                select(Alarm.id).where(
                    Alarm.gateway_id == row.gateway_id,
                    Alarm.rule_key == GATEWAY_SILENCE,
                    Alarm.status != "cleared",
                )
            )
            if gateway_alarm is not None:
                return TargetOutcome("suppressed")
        last_seen = await db.scalar(
            select(func.max(LatestRow.ts)).where(LatestRow.device_id == device_id)
        )
        stale = is_stale(last_seen, threshold, now)
        if stale is None:
            return TargetOutcome("skipped")
        if stale:
            assert last_seen is not None
            value: dict[str, Any] = {
                "lastSeen": last_seen.isoformat(),
                "thresholdSeconds": threshold,
            }
            result = await store.raise_or_touch(
                db,
                tenant_id=tenant_id,
                device_id=device_id,
                rule_key=SILENCE,
                kind=SILENCE,
                severity=SEVERITY,
                condition=None,
                value=value,
                now=now,
            )
            return TargetOutcome(result)
        cleared = await store.clear_open(
            db, device_id=device_id, rule_keys=[SILENCE], reason="recovered", now=now
        )
        return TargetOutcome("fresh", cleared)


# ---- the tenant sweep -----------------------------------------------------------------


def _tally(counts: SweepCounts, outcome: TargetOutcome) -> None:
    counts.cleared += outcome.cleared
    if outcome.result == "raised":
        counts.raised += 1
    elif outcome.result == "touched":
        counts.touched += 1
    elif outcome.result == "fresh":
        counts.ok += 1
    elif outcome.result == "suppressed":
        counts.suppressed += 1
    else:
        counts.skipped += 1


async def _targets(tenant_id: UUID, now: datetime) -> tuple[list[UUID], list[UUID], list[UUID]]:
    """The expired shelves, live physical gateways, and live devices with a threshold or an
    open silence alarm (to clear when the threshold is gone). Each is
    re-checked in its own transaction; this listing only says what to look at."""
    async with tenant_session(tenant_id) as db:
        shelves = (
            await db.scalars(
                select(Alarm.id)
                .where(Alarm.status == "shelved", Alarm.shelved_until <= now)
                .order_by(Alarm.id)
            )
        ).all()
        gateways = (
            await db.scalars(
                select(Gateway.id)
                .where(Gateway.deleted_at.is_(None), Gateway.kind == "physical")
                .order_by(Gateway.id)
            )
        ).all()
        devices = (
            await db.scalars(
                select(Device.id)
                .join(DeviceType, DeviceType.id == Device.device_type_id)
                .where(
                    Device.deleted_at.is_(None),
                    or_(
                        _THRESHOLD_SQL.is_not(None),
                        # No threshold any more, but an open alarm to clear (rule_removed).
                        exists().where(
                            Alarm.device_id == Device.id,
                            Alarm.rule_key == SILENCE,
                            Alarm.status != "cleared",
                        ),
                    ),
                )
                .order_by(Device.id)
            )
        ).all()
    return list(shelves), list(gateways), list(devices)


async def sweep_tenant(tenant_id: UUID, now: datetime) -> SweepCounts:
    """1. Expire shelves. 2. Sweep each live physical gateway. 3. Sweep each live device with
    a threshold, suppressing those behind a silent gateway. One transaction per target; a
    failure is logged, counted as ``errored``, and the sweep goes on."""
    counts = SweepCounts()
    shelves, gateways, devices = await _targets(tenant_id, now)

    for alarm_id in shelves:
        try:
            if await expire_shelf(tenant_id, alarm_id, now=now):
                counts.unshelved += 1
        except Exception:
            logger.exception("silence sweep: shelf expiry of alarm %s failed", alarm_id)
            counts.errored += 1

    silent: set[UUID] = set()
    uncertain: set[UUID] = set()
    for gateway_id in gateways:
        try:
            outcome = await sweep_gateway(tenant_id, gateway_id, now=now)
        except Exception:
            logger.exception("silence sweep: gateway %s failed", gateway_id)
            counts.errored += 1
            uncertain.add(gateway_id)
            continue
        _tally(counts, outcome)
        if outcome.result in ("raised", "touched"):
            silent.add(gateway_id)
            counts.gateways_silent += 1

    frozen_silent, frozen_uncertain = frozenset(silent), frozenset(uncertain)
    for device_id in devices:
        try:
            outcome = await sweep_device(
                tenant_id,
                device_id,
                silent_gateways=frozen_silent,
                uncertain_gateways=frozen_uncertain,
                now=now,
            )
        except Exception:
            logger.exception("silence sweep: device %s failed", device_id)
            counts.errored += 1
            continue
        _tally(counts, outcome)

    return counts
