"""The alarm tool: what is raised, shelved or cleared, and for how long."""

import json
from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms import reads
from sentrel.alarms.models import SEVERITIES
from sentrel.identity.principal import Principal
from sentrel.mcp import cursors
from sentrel.mcp.results import (
    ToolError,
    ToolResult,
    and_more,
    clip_block,
    clip_line,
    server_now,
    stamp,
)
from sentrel.mcp.tools import DEFAULT_LIMIT, MAX_LIMIT, ListOut, ToolSpec, describe
from sentrel.schemas import CamelModel

_CURSOR = "alarms"
# What a caller asks for, and the stored statuses each word covers.
_STATES: dict[str, tuple[str, ...]] = {
    "open": ("active", "acknowledged"),
    "shelved": ("shelved",),
    "cleared": ("cleared",),
    "active": ("active", "acknowledged", "shelved"),
}
_Severity = Literal["critical", "major", "minor", "warning"]
assert set(_Severity.__args__) == set(SEVERITIES)  # type: ignore[attr-defined]


class ZoneRef(CamelModel):
    id: UUID
    name: str


class Target(CamelModel):
    device_id: UUID | None
    gateway_id: UUID | None
    name: str
    zone: ZoneRef | None


class AlarmItem(CamelModel):
    id: UUID
    kind: str
    rule_key: str
    severity: str
    state: Literal["open", "shelved", "cleared"]
    raised_at: datetime
    acknowledged_at: datetime | None
    cleared_at: datetime | None
    open_for_seconds: int
    target: Target
    last_value: Any


class Counts(CamelModel):
    open: int
    shelved: int
    cleared: int


class ListAlarmsOut(ListOut):
    counts: Counts
    alarms: list[AlarmItem]


def _shown(value: Any) -> Any:
    """Free text anywhere inside a JSON value, clipped."""
    if isinstance(value, str):
        return clip_block(value)
    if isinstance(value, list):
        return [_shown(v) for v in value]
    if isinstance(value, dict):
        return {clip_block(str(k)): _shown(v) for k, v in value.items()}
    return value


def _item(row: Any, now: datetime) -> AlarmItem:
    alarm = row.Alarm
    device = alarm.device_id is not None
    return AlarmItem(
        id=alarm.id,
        kind=alarm.kind,
        rule_key=clip_block(alarm.rule_key),
        severity=alarm.severity,
        state=reads.display_state(alarm.status),
        raised_at=alarm.raised_at,
        acknowledged_at=alarm.acknowledged_at,
        cleared_at=alarm.cleared_at,
        open_for_seconds=reads.open_for_seconds(alarm, now),
        target=Target(
            device_id=alarm.device_id,
            gateway_id=alarm.gateway_id,
            name=clip_block((row.device_name if device else row.gateway_name) or ""),
            zone=None
            if row.zone_id is None
            else ZoneRef(id=row.zone_id, name=clip_block(row.zone_name or "")),
        ),
        last_value=_shown(alarm.last_value),
    )


def _line(item: AlarmItem) -> str:
    target = "device" if item.target.device_id is not None else "gateway"
    last = (
        "" if item.last_value is None else f"; last value {clip_line(json.dumps(item.last_value))}"
    )
    zone = item.target.zone
    room = "" if zone is None else f" (room {clip_line(zone.name)})"
    return (
        f"- {item.severity} {item.kind} [{clip_line(item.rule_key)}] id {item.id}, {item.state}: "
        f"{target} {clip_line(item.target.name)}{room}, raised {stamp(item.raised_at)}, "
        f"open for {item.open_for_seconds}s" + last
    )


async def list_alarms(
    db: AsyncSession,
    principal: Principal,
    site_id: Annotated[
        UUID | None,
        Field(
            alias="siteId",
            description="Only alarms at this site; a site's id, from list_sites.",
        ),
    ] = None,
    device_id: Annotated[
        UUID | None,
        Field(
            alias="deviceId",
            description="Only alarms on this device; a device's id, from find_devices.",
        ),
    ] = None,
    state: Annotated[
        Literal["open", "shelved", "cleared", "active"],
        Field(
            description=(
                "Which alarms: open (raised, not shelved), shelved, cleared, or active "
                "(open plus shelved, the default). Choose it yourself."
            ),
        ),
    ] = "active",
    severity: Annotated[
        _Severity | None,
        Field(description="Only alarms of this severity: critical, major, minor or warning."),
    ] = None,
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_LIMIT,
            description=(
                f"How many alarms to return, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}). "
                "No tool supplies it; choose it yourself."
            ),
        ),
    ] = DEFAULT_LIMIT,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "The nextCursor of an earlier list_alarms result, to read the page after it. "
                "Leave it out for the first page."
            ),
        ),
    ] = None,
) -> ToolResult:
    now = server_now()
    try:
        await reads.require_filter_targets(db, site_id=site_id, device_id=device_id)
    except reads.ReadError as error:
        raise ToolError(error.message) from None
    filters = reads.Filters(
        statuses=_STATES[state],
        severities=None if severity is None else (severity,),
        device_id=device_id,
        site_id=site_id,
    )
    after = None if cursor is None else cursors.decode(cursor, _CURSOR, (datetime, UUID))
    rows = (await reads.page(db, filters, after, limit))[:limit]
    # The counts describe the scope (site, device, severity), whatever state the page lists.
    scope = replace(filters, statuses=_STATES["active"] + ("cleared",))
    by_status = await reads.count_by_status(db, scope)
    counts = Counts(
        open=by_status.get("active", 0) + by_status.get("acknowledged", 0),
        shelved=by_status.get("shelved", 0),
        cleared=by_status.get("cleared", 0),
    )
    total = sum(n for status, n in by_status.items() if status in _STATES[state])

    more, next_cursor = 0, None
    if rows:
        last = rows[-1].Alarm
        position = (last.raised_at, last.id)
        more = sum((await reads.count_by_status(db, filters, position)).values())
        if more:
            next_cursor = cursors.encode(_CURSOR, *position)

    alarms = [_item(row, now) for row in rows]
    data = ListAlarmsOut(
        server_now=now,
        alarms=alarms,
        counts=counts,
        total=total,
        more=more,
        next_cursor=next_cursor,
    )
    lines = [
        f"{len(alarms)} of {total} {state} alarms, as of {stamp(now)}. "
        f"In this scope, whatever the state: {counts.open} open, {counts.shelved} shelved, "
        f"{counts.cleared} cleared."
    ]
    lines += [_line(item) for item in alarms]
    if more:
        lines.append("Pass nextCursor back as cursor for the rest.")
    return ToolResult(text=and_more(lines, more), data=data)


TOOLS = (
    ToolSpec(
        name="list_alarms",
        title="List alarms",
        scope="alarms:read",
        description=describe(
            use=(
                "Use this to see which alarms are raised, shelved or cleared, optionally at one "
                "site or on one device, and how long each has been open."
            ),
            returns=(
                "It returns newest raised first each alarm's kind, severity, state, times, "
                "seconds open (to now, or to when it cleared), target and last value, and counts "
                "open and shelved alarms apart."
            ),
            cap=f"It returns at most {MAX_LIMIT} alarms per call; page with nextCursor.",
            then="Use get_device with a target's deviceId to see the device behind an alarm.",
        ),
        output=ListAlarmsOut,
        handler=list_alarms,
    ),
)
