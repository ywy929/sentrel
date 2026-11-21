"""Hierarchy tools: sites, a site's state, zones, and devices."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import ColumnElement, Select, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.models import Alarm
from sentrel.catalogue.models import DeviceType
from sentrel.devices.liveness import Liveness, device_liveness
from sentrel.devices.models import Channel, Device, Gateway
from sentrel.hierarchy.models import Site, Zone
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
from sentrel.mcp.tools import DEFAULT_LIMIT, MAX_LIMIT, ListOut, ToolOut, ToolSpec, describe
from sentrel.schemas import CamelModel
from sentrel.telemetry.models import LatestRow


class SiteItem(CamelModel):
    id: UUID
    slug: str
    name: str
    timezone: str
    write_locked: bool
    zone_count: int
    device_count: int


class ListSitesOut(ListOut):
    sites: list[SiteItem]


_CURSOR = "sites"
_ZONES = "zones"
_DEVICES = "devices"
_STATES = ("silent", "unknown", "reporting")
_LIVE = Site.deleted_at.is_(None)

_ZONE_COUNT = (
    select(func.count())
    .select_from(Zone)
    .where(Zone.site_id == Site.id, Zone.deleted_at.is_(None))
    .correlate(Site)
    .scalar_subquery()
)
_DEVICE_COUNT = (
    select(func.count())
    .select_from(Device)
    .join(Zone, and_(Zone.tenant_id == Device.tenant_id, Zone.id == Device.zone_id))
    .where(Zone.site_id == Site.id, Zone.deleted_at.is_(None), Device.deleted_at.is_(None))
    .correlate(Site)
    .scalar_subquery()
)


async def list_sites(
    db: AsyncSession,
    principal: Principal,
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_LIMIT,
            description=(
                f"How many sites to return, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}). "
                "No tool supplies it; choose it yourself."
            ),
        ),
    ] = DEFAULT_LIMIT,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "The nextCursor of an earlier list_sites result, to read the page after it. "
                "Leave it out for the first page."
            ),
        ),
    ] = None,
) -> ToolResult:
    position = tuple_(Site.created_at, Site.id)
    page = select(Site, _ZONE_COUNT, _DEVICE_COUNT).where(_LIVE)
    if cursor is not None:
        created_at, site_id = cursors.decode(cursor, _CURSOR, (datetime, UUID))
        page = page.where(position > tuple_(created_at, site_id))
    rows = (await db.execute(page.order_by(Site.created_at, Site.id).limit(limit + 1))).all()[
        :limit
    ]
    total = (await db.execute(select(func.count()).select_from(Site).where(_LIVE))).scalar_one()

    more, next_cursor = 0, None
    if rows:
        last = rows[-1][0]
        after = position > tuple_(last.created_at, last.id)
        more = (
            await db.execute(select(func.count()).select_from(Site).where(_LIVE, after))
        ).scalar_one()
        if more:
            next_cursor = cursors.encode(_CURSOR, last.created_at, last.id)

    sites = [
        SiteItem(
            id=site.id,
            slug=site.slug,
            name=clip_block(site.name),
            timezone=site.timezone,
            write_locked=site.write_locked,
            zone_count=zones,
            device_count=devices,
        )
        for site, zones, devices in rows
    ]
    data = ListSitesOut(
        server_now=server_now(), sites=sites, total=total, more=more, next_cursor=next_cursor
    )
    lines = [f"{len(sites)} of {total} sites, as of {stamp(data.server_now)}."]
    lines += [
        f"- {clip_line(site.name)} [{site.slug}] id {site.id}: {site.zone_count} zones, "
        f"{site.device_count} devices, time zone {site.timezone}"
        + (", writes locked" if site.write_locked else "")
        for site in sites
    ]
    if more:
        lines.append("Pass nextCursor back as cursor for the rest.")
    return ToolResult(text=and_more(lines, more), data=data)


# ---- devices: shared by site_overview, find_devices and get_device ------------------------

NOT_FOUND = "No site/zone/device with that id; call list_sites / find_devices to get one."
WORST_CAP = 20
_LivenessName = Literal["reporting", "silent", "unknown"]


class Ref(CamelModel):
    id: UUID
    name: str


class DeviceItem(CamelModel):
    id: UUID
    name: str
    external_id: str
    type: str
    zone: Ref
    site: Ref
    in_service: bool
    last_report_at: datetime | None
    seconds_since_last_report: int | None
    liveness: _LivenessName
    liveness_reason: str | None


class Counts(CamelModel):
    devices: int
    in_service: int
    out_of_service: int
    reporting: int
    silent: int
    unknown: int


class SiteOverviewOut(ToolOut):
    site: Ref
    counts: Counts
    open_alarms: int | None
    shelved_alarms: int | None
    worst: list[DeviceItem]
    more: int


class ZoneItem(CamelModel):
    id: UUID
    name: str
    device_count: int


class ListZonesOut(ListOut):
    zones: list[ZoneItem]


class FindDevicesOut(ListOut):
    devices: list[DeviceItem]


class GatewayInfo(CamelModel):
    id: UUID
    kind: str
    transport: str


class ChannelItem(CamelModel):
    key: str
    data_type: str
    unit: str | None


class ReadingItem(CamelModel):
    key: str
    value: float | bool | str | None
    at: datetime


class GetDeviceOut(ToolOut):
    device: DeviceItem
    gateway: GatewayInfo
    channels: list[ChannelItem]
    open_alarms: int | None
    shelved_alarms: int | None
    readings: list[ReadingItem] | None


async def _alarm_counts(db: AsyncSession, target: ColumnElement[bool]) -> tuple[int, int]:
    """(open, shelved) alarms on a target, as list_alarms counts them: open is active plus
    acknowledged; shelved and cleared ones are not open."""
    by_status = dict(
        (
            await db.execute(
                select(Alarm.status, func.count()).where(target).group_by(Alarm.status)
            )
        ).all()
    )
    return by_status.get("active", 0) + by_status.get("acknowledged", 0), by_status.get(
        "shelved", 0
    )


def _device_rows() -> Select[Device, str, Zone, Site]:
    """Live devices with their type, zone and site, newest last (the order cursors follow)."""
    return (
        select(Device, DeviceType.name, Zone, Site)
        .join(DeviceType, DeviceType.id == Device.device_type_id)
        .join(Zone, and_(Zone.tenant_id == Device.tenant_id, Zone.id == Device.zone_id))
        .join(Site, and_(Site.tenant_id == Zone.tenant_id, Site.id == Zone.site_id))
        .where(Device.deleted_at.is_(None), Zone.deleted_at.is_(None))
        .order_by(Device.created_at, Device.id)
    )


def _item(row: Any, live: Liveness) -> DeviceItem:
    device, type_name, zone, site = row
    return DeviceItem(
        id=device.id,
        name=clip_block(device.name),
        external_id=device.external_id,
        type=clip_block(type_name),
        zone=Ref(id=zone.id, name=clip_block(zone.name)),
        site=Ref(id=site.id, name=clip_block(site.name)),
        in_service=device.in_service,
        last_report_at=live.last_report_at,
        seconds_since_last_report=live.seconds_since,
        liveness=live.state,
        liveness_reason=live.reason,
    )


def _state_words(item: DeviceItem) -> str:
    state: str = item.liveness
    if item.liveness_reason is not None:
        state += f" ({item.liveness_reason.replace('_', ' ')})"
    since = (
        "never reported"
        if item.seconds_since_last_report is None
        else f"last report {item.seconds_since_last_report}s ago"
    )
    return f"{state}, {since}"


def _device_line(item: DeviceItem) -> str:
    return (
        f"- {clip_line(item.name)} [{clip_line(item.external_id)}] id {item.id}: "
        f"{_state_words(item)}; "
        f"type {clip_line(item.type)}, zone {clip_line(item.zone.name)}, "
        f"site {clip_line(item.site.name)}" + ("" if item.in_service else ", out of service")
    )


async def _live_site(db: AsyncSession, site_id: UUID) -> Site:
    site = (await db.scalars(select(Site).where(Site.id == site_id, _LIVE))).one_or_none()
    if site is None:
        raise ToolError(NOT_FOUND)
    return site


async def _live_zone(db: AsyncSession, zone_id: UUID) -> Zone:
    zone = (
        await db.scalars(select(Zone).where(Zone.id == zone_id, Zone.deleted_at.is_(None)))
    ).one_or_none()
    if zone is None:
        raise ToolError(NOT_FOUND)
    return zone


_SITE_ID = Field(
    alias="siteId",
    description="A site's id, from list_sites or from the site field of an earlier result.",
)


async def site_overview(
    db: AsyncSession,
    principal: Principal,
    site_id: Annotated[UUID, _SITE_ID],
) -> ToolResult:
    now = server_now()
    site = await _live_site(db, site_id)
    in_site = _device_rows().where(Zone.site_id == site.id)
    rows = (await db.execute(in_site)).all()
    live = await device_liveness(db, in_site.with_only_columns(Device.id).order_by(None), now)
    items = [_item(row, live[row[0].id]) for row in rows]

    in_service = [i for i in items if i.in_service]
    tally = {state: sum(1 for i in in_service if i.liveness == state) for state in _STATES}
    counts = Counts(
        devices=len(items),
        in_service=len(in_service),
        out_of_service=len(items) - len(in_service),
        **tally,
    )
    ranked = sorted(
        in_service,
        key=lambda i: (_STATES.index(i.liveness), -(i.seconds_since_last_report or -1)),
    )
    worst, more = ranked[:WORST_CAP], max(0, len(ranked) - WORST_CAP)

    open_alarms = shelved_alarms = None
    if "alarms:read" in principal.scopes:
        site_devices = (
            select(Device.id)
            .join(Zone, and_(Zone.tenant_id == Device.tenant_id, Zone.id == Device.zone_id))
            .where(
                Zone.site_id == site.id,
                Zone.deleted_at.is_(None),
                Device.deleted_at.is_(None),
            )
        )
        site_gateways = select(Gateway.id).where(
            Gateway.site_id == site.id, Gateway.deleted_at.is_(None)
        )
        open_alarms, shelved_alarms = await _alarm_counts(
            db, or_(Alarm.device_id.in_(site_devices), Alarm.gateway_id.in_(site_gateways))
        )

    data = SiteOverviewOut(
        server_now=now,
        site=Ref(id=site.id, name=clip_block(site.name)),
        counts=counts,
        open_alarms=open_alarms,
        shelved_alarms=shelved_alarms,
        worst=worst,
        more=more,
    )
    lines = [
        f"Site {clip_line(site.name)} [{clip_line(site.slug)}] id {site.id}, as of {stamp(now)}.",
        f"{counts.devices} devices: {counts.in_service} in service, "
        f"{counts.out_of_service} out of service. "
        f"Of those in service: {counts.reporting} reporting, {counts.silent} silent, "
        f"{counts.unknown} unknown.",
    ]
    if open_alarms is None:
        lines.append("Open alarms are not shown: this key lacks the alarms:read scope.")
    else:
        lines.append(f"{open_alarms} open alarms at this site, {shelved_alarms} shelved.")
    if worst:
        lines.append(f"Worst {len(worst)} devices in service, silent first:")
        lines += [_device_line(item) for item in worst]
    return ToolResult(text=and_more(lines, more), data=data)


async def list_zones(
    db: AsyncSession,
    principal: Principal,
    site_id: Annotated[UUID, _SITE_ID],
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_LIMIT,
            description=(
                f"How many zones to return, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}). "
                "No tool supplies it; choose it yourself."
            ),
        ),
    ] = DEFAULT_LIMIT,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "The nextCursor of an earlier list_zones result, to read the page after it. "
                "Leave it out for the first page."
            ),
        ),
    ] = None,
) -> ToolResult:
    now = server_now()
    site = await _live_site(db, site_id)
    live = Zone.site_id == site.id, Zone.deleted_at.is_(None)
    position = tuple_(Zone.created_at, Zone.id)
    device_count = (
        select(func.count())
        .select_from(Device)
        .where(Device.zone_id == Zone.id, Device.deleted_at.is_(None))
        .correlate(Zone)
        .scalar_subquery()
    )
    page = select(Zone, device_count).where(*live)
    if cursor is not None:
        created_at, zone_id = cursors.decode(cursor, _ZONES, (datetime, UUID))
        page = page.where(position > tuple_(created_at, zone_id))
    rows = (await db.execute(page.order_by(Zone.created_at, Zone.id).limit(limit + 1))).all()
    more_rows, rows = rows[limit:], rows[:limit]
    total = (await db.execute(select(func.count()).select_from(Zone).where(*live))).scalar_one()
    more, next_cursor = 0, None
    if more_rows:
        last = rows[-1][0]
        after = position > tuple_(last.created_at, last.id)
        more = (
            await db.execute(select(func.count()).select_from(Zone).where(*live, after))
        ).scalar_one()
        next_cursor = cursors.encode(_ZONES, last.created_at, last.id)

    zones = [
        ZoneItem(id=zone.id, name=clip_block(zone.name), device_count=count) for zone, count in rows
    ]
    data = ListZonesOut(
        server_now=now, zones=zones, total=total, more=more, next_cursor=next_cursor
    )
    lines = [f"{len(zones)} of {total} zones in {clip_line(site.name)}, as of {stamp(now)}."]
    lines += [
        f"- {clip_line(zone.name)} id {zone.id}: {zone.device_count} devices" for zone in zones
    ]
    if more:
        lines.append("Pass nextCursor back as cursor for the rest.")
    return ToolResult(text=and_more(lines, more), data=data)


async def find_devices(
    db: AsyncSession,
    principal: Principal,
    site_id: Annotated[
        UUID | None,
        Field(
            alias="siteId",
            description=(
                "Only devices in this site; an id from list_sites. Leave out for all sites."
            ),
        ),
    ] = None,
    zone_id: Annotated[
        UUID | None,
        Field(
            alias="zoneId",
            description=(
                "Only devices in this zone; an id from list_zones. Leave out for all zones."
            ),
        ),
    ] = None,
    liveness: Annotated[
        _LivenessName | None,
        Field(
            description=(
                "Only devices in service in this liveness state: reporting, silent or unknown "
                "(out-of-service devices are not judged). Needs siteId or zoneId. "
                "Leave out for every state, out-of-service devices included."
            ),
        ),
    ] = None,
    name_contains: Annotated[
        str | None,
        Field(
            alias="nameContains",
            description="Only devices whose name contains this text, ignoring case.",
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_LIMIT,
            description=(
                f"How many devices to return, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT}). "
                "No tool supplies it; choose it yourself."
            ),
        ),
    ] = DEFAULT_LIMIT,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "The nextCursor of an earlier find_devices result, to read the page after it. "
                "Leave it out for the first page."
            ),
        ),
    ] = None,
) -> ToolResult:
    if liveness is not None and site_id is None and zone_id is None:
        raise ToolError("liveness needs siteId or zoneId.")
    after = None
    if cursor is not None:
        after = cursors.decode(cursor, _DEVICES, (datetime, UUID))
    now = server_now()
    if site_id is not None:
        await _live_site(db, site_id)
    if zone_id is not None:
        await _live_zone(db, zone_id)

    match = _device_rows()
    if site_id is not None:
        match = match.where(Zone.site_id == site_id)
    if zone_id is not None:
        match = match.where(Zone.id == zone_id)
    if name_contains is not None:
        match = match.where(Device.name.icontains(name_contains, autoescape=True))
    position = tuple_(Device.created_at, Device.id)
    live: dict[UUID, Liveness] = {}
    if liveness is None:
        # Paged in SQL: only the page's rows are read.
        counted = select(func.count()).select_from(match.order_by(None).subquery())
        total = (await db.execute(counted)).scalar_one()
        paged = match if after is None else match.where(position > tuple_(*after))
        fetched = (await db.execute(paged.limit(limit + 1))).all()
        page = fetched[:limit]
        more = 0
        if len(fetched) > limit:
            last = page[-1][0]
            beyond = match.where(position > tuple_(last.created_at, last.id))
            more = (
                await db.execute(select(func.count()).select_from(beyond.order_by(None).subquery()))
            ).scalar_one()
    else:
        # Liveness is computed, not stored: judge every device in the (site or zone) scope.
        rows = list((await db.execute(match)).all())
        live = await device_liveness(db, match.with_only_columns(Device.id).order_by(None), now)
        rows = [row for row in rows if row[0].in_service and live[row[0].id].state == liveness]
        total = len(rows)
        if after is not None:
            rows = [row for row in rows if (row[0].created_at, row[0].id) > tuple(after)]
        page, more = rows[:limit], max(0, len(rows) - limit)
    live.update(await device_liveness(db, [r[0].id for r in page if r[0].id not in live], now))
    devices = [_item(row, live[row[0].id]) for row in page]

    next_cursor = None
    if more:
        last = page[-1][0]
        next_cursor = cursors.encode(_DEVICES, last.created_at, last.id)
    data = FindDevicesOut(
        server_now=now, devices=devices, total=total, more=more, next_cursor=next_cursor
    )
    lines = [f"{len(devices)} of {total} devices, as of {stamp(now)}."]
    lines += [_device_line(item) for item in devices]
    if more:
        lines.append("Pass nextCursor back as cursor for the rest.")
    return ToolResult(text=and_more(lines, more), data=data)


async def get_device(
    db: AsyncSession,
    principal: Principal,
    device_id: Annotated[
        UUID,
        Field(
            alias="deviceId",
            description="A device's id, from find_devices or site_overview.",
        ),
    ],
) -> ToolResult:
    now = server_now()
    row = (await db.execute(_device_rows().where(Device.id == device_id))).one_or_none()
    if row is None:
        raise ToolError(NOT_FOUND)
    device = row[0]
    live = (await device_liveness(db, [device.id], now))[device.id]
    item = _item(row, live)
    gateway = (await db.scalars(select(Gateway).where(Gateway.id == device.gateway_id))).one()
    channels = [
        ChannelItem(
            key=c.key, data_type=c.data_type, unit=None if c.unit is None else clip_block(c.unit)
        )
        for c in (
            await db.scalars(
                select(Channel).where(Channel.device_id == device.id).order_by(Channel.key)
            )
        ).all()
    ]

    readings = None
    if "telemetry:read" in principal.scopes:
        latest = (
            await db.scalars(
                select(LatestRow)
                .where(LatestRow.device_id == device.id)
                .order_by(LatestRow.channel_key)
            )
        ).all()
        readings = [
            ReadingItem(
                key=r.channel_key,
                value=clip_block(r.val_str)
                if r.val_str is not None
                else (r.val_bool if r.val_bool is not None else r.val_num),
                at=r.ts,
            )
            for r in latest
        ]
    open_alarms = shelved_alarms = None
    if "alarms:read" in principal.scopes:
        open_alarms, shelved_alarms = await _alarm_counts(db, Alarm.device_id == device.id)

    data = GetDeviceOut(
        server_now=now,
        device=item,
        gateway=GatewayInfo(id=gateway.id, kind=gateway.kind, transport=gateway.transport),
        channels=channels,
        open_alarms=open_alarms,
        shelved_alarms=shelved_alarms,
        readings=readings,
    )
    lines = [
        f"Device {clip_line(item.name)} [{clip_line(item.external_id)}] id {item.id}, "
        f"as of {stamp(now)}.",
        f"Type {clip_line(item.type)}; zone {clip_line(item.zone.name)} id {item.zone.id}; "
        f"site {clip_line(item.site.name)} id {item.site.id}; "
        + ("in service." if item.in_service else "out of service."),
        f"Liveness: {_state_words(item)}.",
        f"Gateway id {gateway.id}: {gateway.kind}, transport {gateway.transport}.",
        "Channels: "
        + (
            ", ".join(
                f"{c.key} ({c.data_type}{'' if c.unit is None else ', ' + clip_line(c.unit)})"
                for c in channels
            )
            or "none"
        )
        + ".",
    ]
    if readings is None:
        lines.append("Latest readings are not shown: this key lacks the telemetry:read scope.")
    else:
        lines += [f"- {r.key} = {clip_line(str(r.value))} at {stamp(r.at)}" for r in readings] or [
            "No readings yet."
        ]
    if open_alarms is None:
        lines.append("Open alarms are not shown: this key lacks the alarms:read scope.")
    else:
        lines.append(f"{open_alarms} open alarms on this device, {shelved_alarms} shelved.")
    return ToolResult(text="\n".join(lines), data=data)


TOOLS = (
    ToolSpec(
        name="list_sites",
        title="List sites",
        scope="hierarchy:read",
        description=describe(
            use=(
                "Use this first when you do not yet know which site a question is about, "
                "or need a site's id."
            ),
            returns=(
                "It returns each site's id, slug, name, time zone and write lock, with how many "
                "live zones and devices it holds, plus the total number of sites."
            ),
            cap=f"Pages hold {DEFAULT_LIMIT} sites by default and at most {MAX_LIMIT}.",
            then="Pass a site's id to site_overview for its state, or to list_zones.",
        ),
        output=ListSitesOut,
        handler=list_sites,
    ),
    ToolSpec(
        name="site_overview",
        title="Site overview",
        scope="hierarchy:read",
        description=describe(
            use=(
                "Use this to see how a site is doing right now: how many of its devices are "
                "reporting, silent, unknown or out of service, and which need attention."
            ),
            returns=(
                "It returns the counts, the numbers of open and shelved alarms when the key may "
                "read alarms, and the devices in service that are worst off: silent first, longest "
                "silence first, then unknown, then reporting."
            ),
            cap=f"The worst list holds {WORST_CAP} devices; the rest are counted as more.",
            then=(
                "The full list is find_devices with the site's id and a liveness filter. "
                "Pass a device's id to get_device for one device."
            ),
        ),
        output=SiteOverviewOut,
        handler=site_overview,
    ),
    ToolSpec(
        name="list_zones",
        title="List zones",
        scope="hierarchy:read",
        description=describe(
            use="Use this to see the zones (rooms, freezers) of one site, or to find a zone's id.",
            returns="It returns each zone's id and name with how many live devices it holds.",
            cap=f"Pages hold {DEFAULT_LIMIT} zones by default and at most {MAX_LIMIT}.",
            then="Pass a zone's id to find_devices to list the devices in it.",
        ),
        output=ListZonesOut,
        handler=list_zones,
    ),
    ToolSpec(
        name="find_devices",
        title="Find devices",
        scope="hierarchy:read",
        description=describe(
            use=(
                "Use this to list devices, narrowed by site, zone, a liveness state or part of "
                "a name; for example every silent device in a site."
            ),
            returns=(
                "It returns each device's id, name, external id, type, zone, site, whether it "
                "is in service, and its liveness with the time of its last report."
            ),
            cap=f"Pages hold {DEFAULT_LIMIT} devices by default and at most {MAX_LIMIT}.",
            then="Pass a device's id to get_device for its channels, readings and alarms.",
        ),
        output=FindDevicesOut,
        handler=find_devices,
    ),
    ToolSpec(
        name="get_device",
        title="Get device",
        scope="hierarchy:read",
        description=describe(
            use="Use this to look closely at one device whose id you already have.",
            returns=(
                "It returns the device with its type, channels, gateway kind and transport and "
                "liveness; its latest readings when the key may read telemetry; and its open and "
                "shelved alarm counts when the key may read alarms."
            ),
            cap="It describes exactly one device, so nothing is capped.",
            then="Use the telemetry and alarm tools for history or the alarms themselves.",
        ),
        output=GetDeviceOut,
        handler=get_device,
    ),
)
