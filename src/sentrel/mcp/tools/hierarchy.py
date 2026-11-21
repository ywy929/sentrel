"""Hierarchy tools: the tenant's sites."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field
from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.identity.principal import Principal
from sentrel.mcp import cursors
from sentrel.mcp.results import ToolResult, and_more, clip_block, clip_line, server_now, stamp
from sentrel.mcp.tools import DEFAULT_LIMIT, MAX_LIMIT, ListOut, ToolSpec, describe
from sentrel.schemas import CamelModel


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
)
