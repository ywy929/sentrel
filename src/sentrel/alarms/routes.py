"""The alarm workflow API: list, summary, get, acknowledge, shelve, unshelve, clear.

**Locking.** Every transition runs ``SELECT ... FOR UPDATE`` on the one alarm row, then
updates it in the same transaction. Two operators racing on one alarm queue on the row; the
second re-reads the first's committed state (so an acknowledge keeps its first actor) and
decides from that. No target advisory lock is taken: a transition writes only this row and
evaluation's writes to it (a touch, a clear) wait on the same row lock, so they serialise
with us. This handler holds a row lock on ``alarms`` only and never waits on a target lock
while holding it, so it cannot join a cycle with the delete cascades or evaluation, which
take the target lock first and an alarm row after.

**Deleted targets.** Names are joined without a ``deleted_at`` filter, so an alarm stays
readable by id (and, when asked for, in a ``status=cleared`` list) after its device,
gateway, zone or site is soft-deleted; the alarm rows of a deleted target are cleared with
reason ``target_deleted`` and kept as history.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, Field
from sqlalchemy import Select, func, join, select, tuple_

from sentrel.alarms.models import SEVERITIES, Alarm
from sentrel.cursors import decode_cursor, encode_cursor, invalid_cursor, utc_instant
from sentrel.devices.models import Device, Gateway
from sentrel.errors import AppError, Conflict, NotFound
from sentrel.hierarchy.models import Zone
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel, Page

router = APIRouter(prefix="/alarms", tags=["alarms"])

ReadAlarms = Annotated[Principal, Depends(require("alarms:read"))]
WriteAlarms = Annotated[Principal, Depends(require("alarms:write"))]

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_NOTE_LENGTH = 1000
MAX_SHELVE = timedelta(days=7)

Status = Literal["active", "acknowledged", "shelved", "cleared"]
Severity = Literal["critical", "major", "minor", "warning"]
Kind = Literal["threshold", "silence", "gateway_silence"]
DEFAULT_STATUSES: tuple[Status, ...] = ("active", "acknowledged")


class AlarmTarget(CamelModel):
    type: Literal["device", "gateway"]
    id: UUID
    name: str


class AlarmOut(CamelModel):
    id: UUID
    kind: str
    rule_key: str
    severity: str
    status: str
    condition: str | None
    last_value: Any
    target: AlarmTarget
    zone_id: UUID | None
    site_id: UUID
    raised_at: datetime
    last_evaluated_at: datetime
    acknowledged_at: datetime | None
    shelved_until: datetime | None
    cleared_at: datetime | None
    acknowledged_by: UUID | None
    shelved_by: UUID | None
    cleared_by: UUID | None
    clear_reason: str | None
    notes: str | None
    open_for_seconds: int
    server_time: datetime


class Note(CamelModel):
    notes: Annotated[str, Field(min_length=1, max_length=MAX_NOTE_LENGTH)] | None = None


class ShelveBody(Note):
    until: AwareDatetime


class SeverityCounts(CamelModel):
    critical: int = 0
    major: int = 0
    minor: int = 0
    warning: int = 0


class OpenCounts(CamelModel):
    active: int = 0
    acknowledged: int = 0


class AlarmSummary(CamelModel):
    open: OpenCounts
    shelved: int
    by_severity: SeverityCounts


# ---- reads ----------------------------------------------------------------------------


# Outer joins and no ``deleted_at`` filter: see the module docstring.
_FROM = (
    join(Alarm, Device, Device.id == Alarm.device_id, isouter=True)
    .join(Zone, Zone.id == Device.zone_id, isouter=True)
    .join(Gateway, Gateway.id == Alarm.gateway_id, isouter=True)
)


_SITE_ID = func.coalesce(Zone.site_id, Gateway.site_id)


def _item_stmt() -> Select[Alarm, str, str, UUID, UUID]:
    return select(
        Alarm,
        Device.name.label("device_name"),
        Gateway.name.label("gateway_name"),
        Device.zone_id.label("zone_id"),
        _SITE_ID.label("site_id"),
    ).select_from(_FROM)


def _out(row: Any, now: datetime) -> AlarmOut:
    alarm: Alarm = row.Alarm
    if alarm.device_id is not None:
        target = AlarmTarget(type="device", id=alarm.device_id, name=row.device_name)
    else:
        assert alarm.gateway_id is not None  # the one_target check
        target = AlarmTarget(type="gateway", id=alarm.gateway_id, name=row.gateway_name)
    end = alarm.cleared_at if alarm.cleared_at is not None else now
    return AlarmOut(
        id=alarm.id,
        kind=alarm.kind,
        rule_key=alarm.rule_key,
        severity=alarm.severity,
        status=alarm.status,
        condition=alarm.condition,
        last_value=alarm.last_value,
        target=target,
        zone_id=row.zone_id,
        site_id=row.site_id,
        raised_at=alarm.raised_at,
        last_evaluated_at=alarm.last_evaluated_at,
        acknowledged_at=alarm.acknowledged_at,
        shelved_until=alarm.shelved_until,
        cleared_at=alarm.cleared_at,
        acknowledged_by=alarm.acknowledged_by,
        shelved_by=alarm.shelved_by,
        cleared_by=alarm.cleared_by,
        clear_reason=alarm.clear_reason,
        notes=alarm.notes,
        open_for_seconds=max(0, int((end - alarm.raised_at).total_seconds())),
        server_time=now,
    )


async def _load_out(db: TenantDb, alarm_id: UUID) -> AlarmOut:
    row = (await db.execute(_item_stmt().where(Alarm.id == alarm_id))).one_or_none()
    if row is None:
        raise NotFound("Alarm not found")
    return _out(row, datetime.now(UTC))


def _encode(alarm: Alarm) -> str:
    return encode_cursor(json.dumps([alarm.raised_at.isoformat(), str(alarm.id)]))


def _decode(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = json.loads(decode_cursor(cursor))
        if not (
            isinstance(raw, list)
            and len(raw) == 2
            and isinstance(raw[0], str)
            and isinstance(raw[1], str)
        ):
            raise ValueError("bad shape")
        raw[1].encode("utf-8")  # a lone surrogate raises UnicodeEncodeError, a ValueError
        ts = datetime.fromisoformat(raw[0])
        if ts.tzinfo is None:
            raise ValueError("naive timestamp")
        return ts.astimezone(UTC), UUID(raw[1])
    except (ValueError, OverflowError, RecursionError):  # JSONDecodeError is a ValueError
        raise invalid_cursor() from None


@router.get("", response_model=Page[AlarmOut])
async def list_alarms(
    principal: ReadAlarms,
    db: TenantDb,
    status: Annotated[list[Status] | None, Query()] = None,
    severity: Annotated[list[Severity] | None, Query()] = None,
    kind: Annotated[Kind | None, Query()] = None,
    device_id: Annotated[UUID | None, Query(alias="deviceId")] = None,
    gateway_id: Annotated[UUID | None, Query(alias="gatewayId")] = None,
    zone_id: Annotated[UUID | None, Query(alias="zoneId")] = None,
    site_id: Annotated[UUID | None, Query(alias="siteId")] = None,
    from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    to: Annotated[AwareDatetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[AlarmOut]:
    stmt = _item_stmt().where(Alarm.status.in_(status or DEFAULT_STATUSES))
    if severity:
        stmt = stmt.where(Alarm.severity.in_(severity))
    if kind is not None:
        stmt = stmt.where(Alarm.kind == kind)
    if device_id is not None:
        stmt = stmt.where(Alarm.device_id == device_id)
    if gateway_id is not None:
        stmt = stmt.where(Alarm.gateway_id == gateway_id)
    if zone_id is not None:
        stmt = stmt.where(Device.zone_id == zone_id)
    if site_id is not None:
        stmt = stmt.where(_SITE_ID == site_id)
    if from_ is not None:
        stmt = stmt.where(Alarm.raised_at >= utc_instant(from_))
    if to is not None:
        stmt = stmt.where(Alarm.raised_at < utc_instant(to))
    if cursor is not None:
        stmt = stmt.where(tuple_(Alarm.raised_at, Alarm.id) < tuple_(*_decode(cursor)))
    stmt = stmt.order_by(Alarm.raised_at.desc(), Alarm.id.desc()).limit(limit + 1)
    rows = list((await db.execute(stmt)).all())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = _encode(rows[-1].Alarm)
    now = datetime.now(UTC)
    return Page[AlarmOut](items=[_out(r, now) for r in rows], next_cursor=next_cursor)


@router.get("/summary", response_model=AlarmSummary)
async def alarm_summary(
    principal: ReadAlarms,
    db: TenantDb,
    zone_id: Annotated[UUID | None, Query(alias="zoneId")] = None,
    site_id: Annotated[UUID | None, Query(alias="siteId")] = None,
) -> AlarmSummary:
    stmt = (
        select(Alarm.status, Alarm.severity, func.count())
        .select_from(_FROM)
        .where(Alarm.status.in_(("active", "acknowledged", "shelved")))
        .group_by(Alarm.status, Alarm.severity)
    )
    if zone_id is not None:
        stmt = stmt.where(Device.zone_id == zone_id)
    if site_id is not None:
        stmt = stmt.where(_SITE_ID == site_id)
    open_counts: dict[str, int] = {"active": 0, "acknowledged": 0}
    by_severity: dict[str, int] = dict.fromkeys(SEVERITIES, 0)
    shelved = 0
    for row_status, row_severity, count in (await db.execute(stmt)).all():
        if row_status == "shelved":
            shelved += count
        else:
            open_counts[row_status] += count
            by_severity[row_severity] += count
    return AlarmSummary(
        open=OpenCounts(**open_counts), shelved=shelved, by_severity=SeverityCounts(**by_severity)
    )


@router.get("/{alarm_id}", response_model=AlarmOut)
async def get_alarm(alarm_id: UUID, principal: ReadAlarms, db: TenantDb) -> AlarmOut:
    return await _load_out(db, alarm_id)


# ---- transitions ----------------------------------------------------------------------


async def _lock(db: TenantDb, alarm_id: UUID) -> Alarm:
    alarm = (
        await db.scalars(
            select(Alarm)
            .where(Alarm.id == alarm_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if alarm is None:
        raise NotFound("Alarm not found")
    return alarm


def _append_note(alarm: Alarm, note: str | None, principal: Principal, now: datetime) -> None:
    if note is None:
        return
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{stamp} {principal.id}] {note}"
    alarm.notes = line if not alarm.notes else f"{alarm.notes}\n{line}"


def _cleared() -> Conflict:
    return Conflict("alarm_cleared", "The alarm is cleared")


def _shelved() -> Conflict:
    return Conflict("alarm_shelved", "The alarm is shelved; unshelve it first")


@router.post("/{alarm_id}/acknowledge", response_model=AlarmOut)
async def acknowledge(
    alarm_id: UUID, principal: WriteAlarms, db: TenantDb, body: Note | None = None
) -> AlarmOut:
    alarm = await _lock(db, alarm_id)
    if alarm.status == "cleared":
        raise _cleared()
    if alarm.status == "shelved":
        raise _shelved()
    if alarm.status == "active":
        now = datetime.now(UTC)
        alarm.status = "acknowledged"
        alarm.acknowledged_at = now
        alarm.acknowledged_by = principal.id
        _append_note(alarm, body.notes if body else None, principal, now)
        await db.flush()
    return await _load_out(db, alarm_id)


@router.post("/{alarm_id}/shelve", response_model=AlarmOut)
async def shelve(
    alarm_id: UUID, body: ShelveBody, principal: WriteAlarms, db: TenantDb
) -> AlarmOut:
    now = datetime.now(UTC)
    if body.until <= now:
        raise _bad_until("until must be in the future")
    if body.until > now + MAX_SHELVE:
        raise _bad_until("until may be at most 7 days ahead")
    alarm = await _lock(db, alarm_id)
    if alarm.status == "cleared":
        raise _cleared()
    if alarm.status != "shelved":
        alarm.shelved_at = now
    alarm.status = "shelved"
    alarm.shelved_until = body.until
    alarm.shelved_by = principal.id
    _append_note(alarm, body.notes, principal, now)
    await db.flush()
    return await _load_out(db, alarm_id)


def _bad_until(message: str) -> AppError:
    error = {"loc": ["body", "until"], "msg": message, "type": "value_error"}
    return AppError("validation_error", "Request validation failed", 422, {"errors": [error]})


@router.post("/{alarm_id}/unshelve", response_model=AlarmOut)
async def unshelve(
    alarm_id: UUID, principal: WriteAlarms, db: TenantDb, body: Note | None = None
) -> AlarmOut:
    alarm = await _lock(db, alarm_id)
    if alarm.status != "shelved":
        raise Conflict("alarm_not_shelved", "The alarm is not shelved")
    # The status it had before: acknowledged if an acknowledgement time survives, else active.
    alarm.status = "acknowledged" if alarm.acknowledged_at is not None else "active"
    alarm.shelved_at = None
    alarm.shelved_until = None
    alarm.shelved_by = None
    _append_note(alarm, body.notes if body else None, principal, datetime.now(UTC))
    await db.flush()
    return await _load_out(db, alarm_id)


@router.post("/{alarm_id}/clear", response_model=AlarmOut)
async def clear(
    alarm_id: UUID, principal: WriteAlarms, db: TenantDb, body: Note | None = None
) -> AlarmOut:
    alarm = await _lock(db, alarm_id)
    if alarm.status != "cleared":
        now = datetime.now(UTC)
        alarm.status = "cleared"
        alarm.cleared_at = now
        alarm.cleared_by = principal.id
        alarm.clear_reason = "manual"
        _append_note(alarm, body.notes if body else None, principal, now)
        await db.flush()
    return await _load_out(db, alarm_id)
