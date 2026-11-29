"""The alarm list read, shared by the REST route and the MCP ``list_alarms`` tool.

Outer joins and no ``deleted_at`` filter: an alarm stays readable after its device, gateway,
zone or site is soft-deleted (see the routes module docstring). A list is ordered newest
raised first, by ``(raised_at, id)``; the position after a page is that pair of its last row.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Select, func, join, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.models import Alarm, Status
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Site, Zone


class ReadError(Exception):
    """A read refused because a filter names something that does not exist."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


FROM = (
    join(Alarm, Device, Device.id == Alarm.device_id, isouter=True)
    .join(Zone, Zone.id == Device.zone_id, isouter=True)
    .join(Gateway, Gateway.id == Alarm.gateway_id, isouter=True)
)

SITE_ID = func.coalesce(Zone.site_id, Gateway.site_id)


def item_stmt() -> Select[Alarm, str, str, UUID, str, UUID]:
    return select(
        Alarm,
        Device.name.label("device_name"),
        Gateway.name.label("gateway_name"),
        Device.zone_id.label("zone_id"),
        Zone.name.label("zone_name"),
        SITE_ID.label("site_id"),
    ).select_from(FROM)


def open_for_seconds(alarm: Alarm, now: datetime) -> int:
    """Seconds from raised to cleared, or to ``now`` while the alarm is not cleared."""
    end = alarm.cleared_at if alarm.cleared_at is not None else now
    return max(0, int((end - alarm.raised_at).total_seconds()))


DisplayState = Literal["open", "shelved", "cleared"]


def display_state(status: Status) -> DisplayState:
    """The word callers see for a stored status: active and acknowledged are both open."""
    match status:
        case "active" | "acknowledged":
            return "open"
        case "shelved" | "cleared":
            return status


@dataclass(frozen=True)
class Filters:
    statuses: Sequence[str]
    severities: Sequence[str] | None = None
    kind: str | None = None
    rule_keys: Sequence[str] | None = None
    device_id: UUID | None = None
    gateway_id: UUID | None = None
    zone_id: UUID | None = None
    site_id: UUID | None = None
    from_: datetime | None = None  # raised at or after (UTC)
    to: datetime | None = None  # raised before (UTC)


def _where(stmt: Any, f: Filters, after: tuple[datetime, UUID] | None) -> Any:
    stmt = stmt.where(Alarm.status.in_(f.statuses))
    if f.severities:
        stmt = stmt.where(Alarm.severity.in_(f.severities))
    if f.kind is not None:
        stmt = stmt.where(Alarm.kind == f.kind)
    if f.rule_keys:
        stmt = stmt.where(Alarm.rule_key.in_(f.rule_keys))
    if f.device_id is not None:
        stmt = stmt.where(Alarm.device_id == f.device_id)
    if f.gateway_id is not None:
        stmt = stmt.where(Alarm.gateway_id == f.gateway_id)
    if f.zone_id is not None:
        stmt = stmt.where(Device.zone_id == f.zone_id)
    if f.site_id is not None:
        stmt = stmt.where(SITE_ID == f.site_id)
    if f.from_ is not None:
        stmt = stmt.where(Alarm.raised_at >= f.from_)
    if f.to is not None:
        stmt = stmt.where(Alarm.raised_at < f.to)
    if after is not None:
        stmt = stmt.where(tuple_(Alarm.raised_at, Alarm.id) < tuple_(*after))
    return stmt


async def page(
    db: AsyncSession, f: Filters, after: tuple[datetime, UUID] | None, limit: int
) -> list[Any]:
    """Up to ``limit + 1`` rows after ``after``, newest raised first; the extra row says
    another page follows."""
    stmt = _where(item_stmt(), f, after)
    stmt = stmt.order_by(Alarm.raised_at.desc(), Alarm.id.desc()).limit(limit + 1)
    return list((await db.execute(stmt)).all())


async def all_matching(db: AsyncSession, f: Filters) -> list[Any]:
    """Every matching row, newest raised first, with no page cap."""
    stmt = _where(item_stmt(), f, None).order_by(Alarm.raised_at.desc(), Alarm.id.desc())
    return list((await db.execute(stmt)).all())


async def count_by_status(
    db: AsyncSession, f: Filters, after: tuple[datetime, UUID] | None = None
) -> dict[str, int]:
    """How many alarms match, per status, counting only those after ``after``."""
    stmt = _where(select(Alarm.status, func.count()).select_from(FROM), f, after)
    rows = (await db.execute(stmt.group_by(Alarm.status))).all()
    return {status: count for status, count in rows}


async def require_filter_targets(
    db: AsyncSession, *, site_id: UUID | None, device_id: UUID | None
) -> None:
    """Refuse a site or device filter that matches nothing; deleted ones still count, as
    their alarms stay readable."""
    if site_id is not None and await db.scalar(select(Site.id).where(Site.id == site_id)) is None:
        raise ReadError("No site with that id; call list_sites to get one.")
    if (
        device_id is not None
        and await db.scalar(select(Device.id).where(Device.id == device_id)) is None
    ):
        raise ReadError("No device with that id; call find_devices to get one.")
