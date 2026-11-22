"""The silence sweep: shelf expiry, gateway silence, vendor feed health, device silence, for one
tenant.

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
- *Gateway (physical and vendor feed alike):* the gateway row ``FOR SHARE`` (which is also
  the liveness check: a delete holds it ``FOR NO KEY UPDATE`` and cannot commit under us),
  then the gateway's alarm lock, then plain reads (last heard and threshold; or whether any
  live device remains, and the integration) and the alarm write, whose foreign key takes
  ``FOR KEY SHARE`` on the gateway and nothing stronger. A feed's pull markers are read with
  the ``FOR SHARE`` itself, so a pull's marker ``UPDATE`` waits for us (or we for it) and the
  markers cannot move mid-decision.
- *Device:* the device's alarm lock first, then a plain re-read of the device (deleted, in
  service, its type's silence settings, and a vendor gateway's pull interval), then plain
  reads and the alarm write (``FOR KEY SHARE`` on the device through the foreign key). As in
  threshold evaluation, a delete or a take-out-of-service that committed while we waited for
  the lock has already cleared the device's alarms, and the re-read sees it and raises nothing.

Both orders follow the store's rule: row locks on devices/gateways before the target lock,
nothing stronger than ``FOR KEY SHARE`` after it.

**Targets that stop being evaluable.** A device whose type lost its silence settings, and a
gateway left with no live, in-service device that has a threshold, have their open silence
alarm (shelved ones too) cleared with reason ``rule_removed``: there is no rule left that
could ever clear it as ``recovered``. A gateway that has a threshold but no reception in the
retention window is still left as it is.

**Vendor feeds.** ``gateway_silence`` is for physical gateways only. A ``vendor_cloud``
gateway is judged by its feed instead, from the integration and the gateway's pull markers
(never from which vendor it is). The feed is *down* when the integration is deleted (reason
``integration_deleted``) or disabled (``integration_disabled``), is ``auth_failed``
(``auth_failed``), the gateway has ``consecutive_pull_failures`` of at least 3
(``pull_failures``), or no pull was attempted for more than 3 pull intervals
(``no_recent_pull``); the first that holds is the reason. A down feed raises or touches one
``feed_failure`` alarm on the gateway; an up feed clears it as ``recovered``; a gateway with
no live, in-service device left has it cleared as ``rule_removed``.

A device behind a ``vendor_cloud`` gateway is read once per pull, so its latest reading is up
to a pull interval old by design. Its silence threshold is therefore the larger of its type's
and ``(FAILURES_BEFORE_FEED_DOWN + 1)`` pull intervals: device silence cannot fire before a
failing feed has had the pulls it needs to be declared down (and suppress it).

**Suppression.** Gateways are swept before devices. A device whose gateway this sweep found
silent, or whose feed it found down, is counted as ``suppressed`` and its silence alarm is
left exactly as it is (not raised, touched or cleared). If a gateway's own evaluation
failed, its devices are suppressed while it has an open ``gateway_silence`` or
``feed_failure`` alarm, so a failure keeps the last known state rather than letting a silent
gateway's devices raise.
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
from sentrel.vendors.models import VendorIntegration

logger = logging.getLogger("sentrel.alarms.silence")

SILENCE = "silence"
GATEWAY_SILENCE = "gateway_silence"
FEED_FAILURE = "feed_failure"
SEVERITY = "major"
INTERVALS_BEFORE_STALE = 3
FAILURES_BEFORE_FEED_DOWN = 3
PULL_INTERVALS_BEFORE_FEED_DOWN = 3

FeedDownReason = Literal[
    "integration_deleted", "integration_disabled", "auth_failed", "pull_failures", "no_recent_pull"
]

Result = Literal["raised", "touched", "fresh", "skipped", "suppressed"]


@dataclass
class SweepCounts:
    """What a sweep did. ``raised``/``touched``/``cleared`` count alarms (gateway and device);
    ``ok`` counts targets found fresh (a feed found up included); ``feeds_down`` counts vendor
    gateways whose feed is down; ``skipped`` counts targets not evaluated (never
    reported or heard, no threshold, not in service, gone); ``errored`` counts failures."""

    gateways_silent: int = 0
    feeds_down: int = 0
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


def feed_down_reason(
    *,
    integration_live: bool,
    enabled: bool,
    status: str,
    consecutive_failures: int,
    last_attempt_at: datetime | None,
    created_at: datetime,
    pull_interval: int,
    now: datetime,
) -> FeedDownReason | None:
    """Why a vendor gateway's feed is down, or ``None`` when it is up.

    The no-pull clock runs from the last pull attempt; a gateway never attempted measures
    from its ``created_at``, so a just-created gateway is not down before its first scheduled
    pull."""
    if not integration_live:
        return "integration_deleted"
    if not enabled:
        return "integration_disabled"
    if status == "auth_failed":
        return "auth_failed"
    if consecutive_failures >= FAILURES_BEFORE_FEED_DOWN:
        return "pull_failures"
    reference = last_attempt_at if last_attempt_at is not None else created_at
    if now - reference > timedelta(seconds=PULL_INTERVALS_BEFORE_FEED_DOWN * pull_interval):
        return "no_recent_pull"
    return None


def vendor_silence_threshold(threshold: int, pull_interval: int | None) -> int:
    """A device's silence threshold given its gateway's pull interval (``None`` when the
    gateway is not a vendor feed): at least one pull interval per pull the feed may fail
    before it is down, plus the one the reading was already old by."""
    if pull_interval is None:
        return threshold
    return max(threshold, (FAILURES_BEFORE_FEED_DOWN + 1) * pull_interval)


# The same rule as silence_threshold, in SQL, for the smallest threshold behind a gateway.
THRESHOLD_SQL = func.coalesce(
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
            select(func.min(THRESHOLD_SQL))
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
            if last_heard is None:
                raise RuntimeError("a stale gateway has no last-heard time")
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


async def sweep_feed(tenant_id: UUID, gateway_id: UUID, *, now: datetime) -> TargetOutcome:
    """Raise, touch or clear one vendor gateway's ``feed_failure`` alarm. Same lock order as
    ``sweep_gateway``: the gateway row ``FOR SHARE`` (with its pull markers), then its alarm
    lock, then plain reads and the alarm write."""
    async with tenant_session(tenant_id) as db:
        gateway = (
            await db.execute(
                select(
                    Gateway.integration_id,
                    Gateway.created_at,
                    Gateway.last_pull_attempt_at,
                    Gateway.consecutive_pull_failures,
                )
                .where(
                    Gateway.id == gateway_id,
                    Gateway.deleted_at.is_(None),
                    Gateway.kind == "vendor_cloud",
                )
                .with_for_update(read=True)
            )
        ).one_or_none()
        if gateway is None:
            return TargetOutcome("skipped")
        await store.lock_target(db, gateway_id)
        has_devices = await db.scalar(
            select(
                exists().where(
                    Device.gateway_id == gateway_id,
                    Device.deleted_at.is_(None),
                    Device.in_service.is_(True),
                )
            )
        )
        if not has_devices:
            # Nothing is pulled through it any more: an open alarm has lost its rule.
            cleared = await store.clear_open(
                db, gateway_id=gateway_id, rule_keys=[FEED_FAILURE], reason="rule_removed", now=now
            )
            return TargetOutcome("skipped", cleared)
        integration = (
            await db.execute(
                select(
                    VendorIntegration.deleted_at,
                    VendorIntegration.enabled,
                    VendorIntegration.status,
                    VendorIntegration.pull_interval_seconds,
                ).where(VendorIntegration.id == gateway.integration_id)
            )
        ).one()
        reason = feed_down_reason(
            integration_live=integration.deleted_at is None,
            enabled=integration.enabled,
            status=integration.status,
            consecutive_failures=gateway.consecutive_pull_failures,
            last_attempt_at=gateway.last_pull_attempt_at,
            created_at=gateway.created_at,
            pull_interval=integration.pull_interval_seconds,
            now=now,
        )
        if reason is None:
            cleared = await store.clear_open(
                db, gateway_id=gateway_id, rule_keys=[FEED_FAILURE], reason="recovered", now=now
            )
            return TargetOutcome("fresh", cleared)
        last_attempt = gateway.last_pull_attempt_at
        value: dict[str, Any] = {
            "reason": reason,
            "consecutiveFailures": gateway.consecutive_pull_failures,
            "lastAttemptAt": last_attempt.isoformat() if last_attempt is not None else None,
        }
        result = await store.raise_or_touch(
            db,
            tenant_id=tenant_id,
            gateway_id=gateway_id,
            rule_key=FEED_FAILURE,
            kind=FEED_FAILURE,
            severity=SEVERITY,
            condition=None,
            value=value,
            now=now,
        )
        return TargetOutcome(result)


async def sweep_device(
    tenant_id: UUID,
    device_id: UUID,
    *,
    silent_gateways: frozenset[UUID],
    uncertain_gateways: frozenset[UUID],
    now: datetime,
) -> TargetOutcome:
    """Raise, touch or clear one device's ``silence`` alarm, unless its gateway is silent or
    its feed is down (both are in ``silent_gateways``)."""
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
                    VendorIntegration.pull_interval_seconds,
                )
                .join(DeviceType, DeviceType.id == Device.device_type_id)
                .outerjoin(Gateway, Gateway.id == Device.gateway_id)
                .outerjoin(
                    VendorIntegration,
                    (VendorIntegration.id == Gateway.integration_id)
                    & (Gateway.kind == "vendor_cloud"),
                )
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
        threshold = vendor_silence_threshold(threshold, row.pull_interval_seconds)
        if row.gateway_id in silent_gateways:
            return TargetOutcome("suppressed")
        if row.gateway_id in uncertain_gateways:
            gateway_alarm = await db.scalar(
                select(Alarm.id).where(
                    Alarm.gateway_id == row.gateway_id,
                    Alarm.rule_key.in_([GATEWAY_SILENCE, FEED_FAILURE]),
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
            if last_seen is None:
                raise RuntimeError("a stale device has no last-seen time")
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


async def _targets(
    tenant_id: UUID, now: datetime
) -> tuple[list[UUID], list[UUID], list[UUID], list[UUID]]:
    """The expired shelves, live physical gateways, live vendor gateways, and live devices
    with a threshold or an open silence alarm (to clear when the threshold is gone). Each is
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
        feeds = (
            await db.scalars(
                select(Gateway.id)
                .where(Gateway.deleted_at.is_(None), Gateway.kind == "vendor_cloud")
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
                        THRESHOLD_SQL.is_not(None),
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
    return list(shelves), list(gateways), list(feeds), list(devices)


async def sweep_tenant(tenant_id: UUID, now: datetime) -> SweepCounts:
    """1. Expire shelves. 2. Sweep each live physical gateway, then each live vendor gateway's
    feed. 3. Sweep each live device with a threshold, suppressing those behind a silent
    gateway or a down feed. One transaction per target; a
    failure is logged, counted as ``errored``, and the sweep goes on."""
    counts = SweepCounts()
    shelves, gateways, feeds, devices = await _targets(tenant_id, now)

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

    for gateway_id in feeds:
        try:
            outcome = await sweep_feed(tenant_id, gateway_id, now=now)
        except Exception:
            logger.exception("silence sweep: feed of gateway %s failed", gateway_id)
            counts.errored += 1
            uncertain.add(gateway_id)
            continue
        _tally(counts, outcome)
        if outcome.result in ("raised", "touched"):
            silent.add(gateway_id)
            counts.feeds_down += 1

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
