"""The schedule tick: each zone's profile applied as ordinary commands, once per boundary.

``run_tick`` lists the live tenants in a system session (it runs for every tenant and no
request names one), then works on each tenant in its own tenant sessions:

1. **Abandoned.** Every ``pending`` command older than five minutes (a crash between its
   create and its record) is rejected as ``abandoned``, retryable, conditional on
   ``status = 'pending'``.
2. **Schedules.** For each live, enabled schedule of a live zone with a live profile, the
   latest crossed boundary in the site's time zone (``boundaries.latest_crossed``).
3. **Claim.** A boundary later than the stored one (or any, when none is stored) is claimed
   with a conditional ``UPDATE``, committed; only the claimer goes on, so concurrent ticks
   fire each boundary once and a slow or overlapping tick can never send an older step. The
   claim re-reads the schedule and its profile, so a schedule disabled, deleted or re-pointed
   since the list is not fired and a step edited since is honoured. After
   downtime only the latest boundary fires. Editing a step's time to a later instant can make
   it the latest and fire at once; editing it to an earlier one, or editing only its params,
   fires nothing until the next later boundary.
4. **Locked.** On a write-locked site the claim stands but nothing is sent (``locked``), so
   unlocking sends nothing: the next boundary does. The lock is read through the tenant
   session.
5. **Send.** Otherwise one ``issue_command`` per live, in-service device of the profile's
   type in the zone, in id order, issued by the schedule.

Counts: ``fired`` boundaries were claimed and sent, ``locked`` ones claimed and not sent.
``commands`` is the devices commanded, each then ``dispatched`` or ``rejected``. A command
refused at create (no row is written) counts as ``rejected`` and is logged: the type's
commands changed after the profile was saved (``ValidationFailed``), the site was locked
since the lock check or the device's vendor takes no commands (``Conflict``), or the device
went away (``NotFound``). A schedule or tenant that fails outright is logged; the tick goes on.

**Budget.** Steps 1 and 2 run for every tenant first. The schedules of all tenants are then
worked through as one list, starting at a place that moves each minute (``rotation``), and
none is started once ``TICK_BUDGET_S`` has passed since the tick began. Each one left, in any
tenant, is counted ``skipped`` and stays unclaimed, so the next tick fires it, and one warning
gives the count. A schedule already started sends all its commands.
"""

import logging
import time as clocks
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, update

from sentrel.control.boundaries import latest_crossed
from sentrel.control.commands import MESSAGES, ScheduleIssuer, issue_command
from sentrel.control.dispatch import Senders
from sentrel.control.models import Command, ControlProfile, ZoneSchedule
from sentrel.control.write_lock import site_is_locked
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device
from sentrel.errors import Conflict, NotFound, ValidationFailed
from sentrel.hierarchy.models import Site, Zone
from sentrel.rotation import rotated
from sentrel.scheduler import TICK_CADENCE_MINUTES
from sentrel.tenancy.models import Tenant

logger = logging.getLogger("sentrel.control.tick")

ABANDON_AFTER = timedelta(minutes=5)
# Under the scheduler's 300 s request timeout, which also covers a schedule started near the
# end of the budget sending each command (up to 30 s apiece).
TICK_BUDGET_S = 120.0


@dataclass
class TickCounts:
    tenants: int = 0
    schedules: int = 0
    fired: int = 0
    locked: int = 0
    commands: int = 0
    dispatched: int = 0
    rejected: int = 0
    abandoned: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class _Due:
    schedule_id: UUID
    profile_id: UUID
    zone_id: UUID
    site_id: UUID
    timezone: str


@dataclass(frozen=True)
class _Claim:
    device_type_id: UUID
    step: dict[str, Any]


async def _abandon(tenant_id: UUID, now: datetime) -> int:
    async with tenant_session(tenant_id) as db:
        ids = await db.scalars(
            update(Command)
            .where(Command.status == "pending", Command.created_at < now - ABANDON_AFTER)
            .values(
                status="rejected",
                retryable=True,
                error={"class": "abandoned", "message": MESSAGES["abandoned"]},
                finished_at=now,
            )
            .returning(Command.id)
        )
        return len(ids.all())


async def _schedules(tenant_id: UUID) -> list[_Due]:
    async with tenant_session(tenant_id) as db:
        rows = await db.execute(
            select(
                ZoneSchedule.id,
                ZoneSchedule.profile_id,
                Zone.id,
                Zone.site_id,
                Site.timezone,
            )
            .join(Zone, Zone.id == ZoneSchedule.zone_id)
            .join(Site, Site.id == Zone.site_id)
            .join(ControlProfile, ControlProfile.id == ZoneSchedule.profile_id)
            .where(
                ZoneSchedule.deleted_at.is_(None),
                ZoneSchedule.enabled.is_(True),
                Zone.deleted_at.is_(None),
                Site.deleted_at.is_(None),
                ControlProfile.deleted_at.is_(None),
            )
            .order_by(ZoneSchedule.id)
        )
        return [_Due(*row) for row in rows]


async def _claim(tenant_id: UUID, due: _Due, now: datetime) -> _Claim | None:
    """Claim the schedule's latest boundary, judged on the rows as they are now.

    The list was read some time ago and sends are slow, so the schedule must still be live,
    enabled and on the same live profile, and the boundary is computed from the profile's
    current steps. The schedule row is locked while it is read, so concurrent ticks queue and
    the later one sees the stored boundary.
    """
    async with tenant_session(tenant_id) as db:
        row = (
            await db.execute(
                select(ControlProfile.device_type_id, ControlProfile.steps)
                .select_from(ZoneSchedule)
                .join(ControlProfile, ControlProfile.id == ZoneSchedule.profile_id)
                .where(
                    ZoneSchedule.id == due.schedule_id,
                    ZoneSchedule.profile_id == due.profile_id,
                    ZoneSchedule.deleted_at.is_(None),
                    ZoneSchedule.enabled.is_(True),
                    ControlProfile.deleted_at.is_(None),
                )
                .with_for_update(of=ZoneSchedule)
            )
        ).first()
        if row is None:
            return None
        device_type_id, steps = row
        times = [time.fromisoformat(step["at"]) for step in steps]
        boundary, index = latest_crossed(times, ZoneInfo(due.timezone), now)
        claimed = await db.execute(
            update(ZoneSchedule)
            .where(
                ZoneSchedule.id == due.schedule_id,
                or_(
                    ZoneSchedule.last_boundary_at.is_(None),
                    ZoneSchedule.last_boundary_at < boundary,
                ),
            )
            .values(last_boundary_at=boundary)
        )
        if claimed.rowcount != 1:  # type: ignore[attr-defined]
            return None
        return _Claim(device_type_id, steps[index])


async def _apply(
    tenant_id: UUID, due: _Due, now: datetime, senders: Senders, counts: TickCounts
) -> None:
    claim = await _claim(tenant_id, due, now)
    if claim is None:
        return
    async with tenant_session(tenant_id) as db:
        locked = await site_is_locked(db, due.site_id, for_share=False)
        device_ids = (
            await db.scalars(
                select(Device.id)
                .where(
                    Device.zone_id == due.zone_id,
                    Device.device_type_id == claim.device_type_id,
                    Device.in_service.is_(True),
                    Device.deleted_at.is_(None),
                )
                .order_by(Device.id)
            )
        ).all()
    if locked is not False:  # locked, or the site went away since the list
        counts.locked += 1
        return
    counts.fired += 1
    step = claim.step
    for device_id in device_ids:
        counts.commands += 1
        try:
            record = await issue_command(
                tenant_id,
                device_id,
                step["command"],
                step["params"],
                issuer=ScheduleIssuer(due.schedule_id),
                senders=senders,
                now=datetime.now(UTC),
            )
        except (ValidationFailed, Conflict, NotFound) as exc:
            logger.warning(
                "schedule %s: command to device %s refused: %s",
                due.schedule_id,
                device_id,
                exc.code,
            )
            counts.rejected += 1
            continue
        if record.status == "dispatched":
            counts.dispatched += 1
        else:
            counts.rejected += 1


async def run_tick(
    now: datetime,
    *,
    senders: Senders,
    budget_s: float = TICK_BUDGET_S,
    clock: Callable[[], float] = clocks.monotonic,
) -> TickCounts:
    """Reject the abandoned commands and fire every schedule's new boundary, within
    ``budget_s`` (see the module)."""
    start = clock()
    async with system_session() as db:
        tenant_ids = (
            await db.scalars(
                select(Tenant.id).where(Tenant.deleted_at.is_(None)).order_by(Tenant.id)
            )
        ).all()
    counts = TickCounts()
    work: list[tuple[UUID, _Due]] = []
    for tenant_id in tenant_ids:
        counts.tenants += 1
        try:
            counts.abandoned += await _abandon(tenant_id, now)
            schedules = await _schedules(tenant_id)
        except Exception:
            logger.exception("control tick: tenant %s failed", tenant_id)
            continue
        counts.schedules += len(schedules)
        work.extend((tenant_id, due) for due in schedules)
    for tenant_id, due in rotated(work, now, TICK_CADENCE_MINUTES):
        if clock() - start >= budget_s:
            counts.skipped += 1
            continue
        try:
            await _apply(tenant_id, due, now, senders, counts)
        except Exception:
            logger.exception("control tick: schedule %s failed", due.schedule_id)
    if counts.skipped:
        logger.warning(
            "control tick: %.0f s budget spent, %d schedules skipped until the next tick",
            budget_s,
            counts.skipped,
        )
    return counts
