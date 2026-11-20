"""Alarm transitions: lock a target, raise or touch an alarm, clear open alarms, unshelve.

Every function takes the caller's tenant session and never commits.

**Locking.** Every alarm write for a device or gateway happens under that target's
transaction-scoped advisory lock (``lock_target``): a blocking ``pg_advisory_xact_lock``,
never a try-lock. A caller that evaluates (reads latest values or last-heard times, then
raises or clears) takes the lock *before* it reads, so its decision and its write are one
step for that target. The write functions here take the lock again themselves; an advisory
lock is re-entrant within a transaction, so that costs nothing and a forgetful caller is
still serialised. A transaction that needs several targets takes them through
``lock_targets``, which sorts them: two such transactions meet in one order.

Rule for holders of a target lock: after taking it, take no row lock on ``devices``,
``gateways``, ``zones`` or ``sites`` stronger than the ``FOR KEY SHARE`` an alarm insert's
foreign keys take. The delete cascades lock those rows first and the target locks after
(see ``clear_for_targets``); a holder that then waited on one of those rows could deadlock.

A caller that raises must re-check, under the lock, that the target is still live: a
delete that committed while it waited has already cleared the target's alarms.
"""

from collections.abc import Collection, Iterable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Boolean, literal_column, or_, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.models import DEVICE_OPEN, GATEWAY_OPEN, Alarm, ClearReason

# The key is a stable 64-bit hash of "alarm:<uuid>", computed by Postgres, so every process
# and every language derives the same key. Devices and gateways share the key space: their
# ids are UUIDs and do not collide.
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


def _lock_key(target_id: UUID) -> str:
    return f"alarm:{target_id}"


async def lock_target(db: AsyncSession, target_id: UUID) -> None:
    """Block until this transaction holds the alarm lock of one device or gateway."""
    await db.execute(_LOCK, {"key": _lock_key(target_id)})


async def lock_targets(db: AsyncSession, target_ids: Iterable[UUID]) -> None:
    """Take several targets' locks, in ascending id order (devices and gateways mixed)."""
    for target_id in sorted(set(target_ids)):
        await lock_target(db, target_id)


def _one_target(device_id: UUID | None, gateway_id: UUID | None) -> UUID:
    if device_id is not None and gateway_id is None:
        return device_id
    if gateway_id is not None and device_id is None:
        return gateway_id
    raise ValueError("exactly one of device_id and gateway_id must be given")


async def raise_or_touch(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    device_id: UUID | None = None,
    gateway_id: UUID | None = None,
    rule_key: str,
    kind: str,
    severity: str,
    condition: str | None,
    value: Any,
    now: datetime,
) -> Literal["raised", "touched"]:
    """Insert an active alarm for (target, rule), or touch the open one if there is one.

    The conflict target names the partial unique index's columns and repeats its predicate,
    which is how Postgres infers a partial index for ``ON CONFLICT``. A touch moves only
    ``last_evaluated_at``, ``last_value``, ``severity`` and ``condition`` (so a changed
    threshold shows at once): the status, ``raised_at`` and the workflow columns stay, so an
    acknowledged or shelved alarm keeps its status.

    "Raised" or "touched" comes from ``RETURNING (xmax = 0)``: a freshly inserted row version
    has no deleting or locking transaction, so its ``xmax`` is 0; the version an ``ON
    CONFLICT DO UPDATE`` writes carries the updating transaction's id there.
    """
    target = _one_target(device_id, gateway_id)
    await lock_target(db, target)
    column, predicate = (
        (Alarm.device_id, DEVICE_OPEN)
        if device_id is not None
        else (Alarm.gateway_id, GATEWAY_OPEN)
    )
    row = insert(Alarm).values(
        tenant_id=tenant_id,
        device_id=device_id,
        gateway_id=gateway_id,
        rule_key=rule_key,
        kind=kind,
        severity=severity,
        status="active",
        condition=condition,
        raised_at=now,
        last_evaluated_at=now,
        last_value=value,
    )
    stmt = row.on_conflict_do_update(
        index_elements=[column, Alarm.rule_key],
        index_where=text(predicate),
        set_={
            "last_evaluated_at": row.excluded.last_evaluated_at,
            "last_value": row.excluded.last_value,
            "severity": row.excluded.severity,
            "condition": row.excluded.condition,
        },
    ).returning(literal_column("(xmax = 0)", Boolean))
    inserted = (await db.execute(stmt)).scalar_one()
    return "raised" if inserted else "touched"


def _clear_values(
    reason: ClearReason, now: datetime, by: UUID | None, notes: str | None
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "status": "cleared",
        "cleared_at": now,
        "cleared_by": by,
        "clear_reason": reason,
    }
    if notes is not None:
        values["notes"] = notes
    return values


async def clear_open(
    db: AsyncSession,
    *,
    device_id: UUID | None = None,
    gateway_id: UUID | None = None,
    rule_keys: Collection[str] | None,
    reason: ClearReason,
    now: datetime,
    by: UUID | None = None,
    notes: str | None = None,
) -> int:
    """Clear one target's open alarms (all, or only ``rule_keys``); return how many.

    ``by`` is the person clearing, if any; ``notes`` replaces the notes when given.
    """
    target = _one_target(device_id, gateway_id)
    await lock_target(db, target)
    column = Alarm.device_id if device_id is not None else Alarm.gateway_id
    stmt = update(Alarm).where(column == target, Alarm.status != "cleared")
    if rule_keys is not None:
        if not rule_keys:
            return 0
        stmt = stmt.where(Alarm.rule_key.in_(list(rule_keys)))
    result = await db.execute(
        stmt.values(**_clear_values(reason, now, by, notes)).returning(Alarm.id)
    )
    return len(result.all())


async def clear_for_targets(
    db: AsyncSession,
    *,
    device_ids: Collection[UUID] = (),
    gateway_ids: Collection[UUID] = (),
    reason: ClearReason,
    now: datetime,
) -> int:
    """Clear every open alarm of the given devices and gateways; return how many.

    For the delete cascades (``target_deleted``) and taking a device out of service
    (``not_in_service``). The targets' locks are taken first, in ascending id order.

    Deadlock argument for the delete paths: they lock their device, gateway, zone and site
    rows first (``FOR NO KEY UPDATE`` / ``FOR UPDATE``), then the target locks here. A
    holder of a target lock writes only ``alarms`` rows, whose foreign keys take ``FOR KEY
    SHARE`` on the device or gateway; that does not conflict with ``FOR NO KEY UPDATE``, so
    it never waits on a row a delete holds, and the delete's wait on the target lock always
    ends. Two deletes that share a target serialise on that target's row lock before they
    reach the target locks, and the target locks are sorted besides.

    Why deletes lock at all: without it, a raise that committed after this UPDATE took its
    snapshot would leave an open alarm on a deleted target.
    """
    devices, gateways = set(device_ids), set(gateway_ids)
    if not devices and not gateways:
        return 0
    await lock_targets(db, devices | gateways)
    targets = []
    if devices:
        targets.append(Alarm.device_id.in_(devices))
    if gateways:
        targets.append(Alarm.gateway_id.in_(gateways))
    result = await db.execute(
        update(Alarm)
        .where(or_(*targets), Alarm.status != "cleared")
        .values(**_clear_values(reason, now, None, None))
        .returning(Alarm.id)
    )
    return len(result.all())


def unshelve(alarm: Alarm) -> None:
    """Return a shelved alarm (a row the caller holds ``FOR UPDATE``) to its prior status.

    The prior status is ``acknowledged`` when an acknowledgement time survives, else
    ``active``; the shelving fields are emptied. Used by a person's unshelve and by the
    sweep when ``shelved_until`` has passed.
    """
    if alarm.status != "shelved":
        raise ValueError("the alarm is not shelved")
    alarm.status = "acknowledged" if alarm.acknowledged_at is not None else "active"
    alarm.shelved_at = None
    alarm.shelved_until = None
    alarm.shelved_by = None
