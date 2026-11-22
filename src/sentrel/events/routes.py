"""Events: a service principal pushes them for one device; people and services read them."""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, Field, StringConstraints
from sqlalchemy import select, tuple_

from sentrel.cursors import decode_cursor, encode_cursor, invalid_cursor, utc_instant
from sentrel.devices.routes_devices import load_device
from sentrel.errors import NotFound, body_error
from sentrel.events.ingest import TYPE_PATTERN, EventIn, StrictEventInvalid, ingest_events
from sentrel.events.models import Event
from sentrel.hierarchy.models import Site, Zone
from sentrel.identity.deps import TenantDb, require, tenant_id_of
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery
from sentrel.schemas import CamelModel, Page

router = APIRouter(tags=["events"])

WriteEvents = Annotated[Principal, Depends(require("events:write"))]
ReadTelemetry = Annotated[Principal, Depends(require("telemetry:read"))]

EventType = Annotated[str, StringConstraints(pattern=TYPE_PATTERN.pattern)]


class EventPush(CamelModel):
    type: EventType
    ts: AwareDatetime
    body: dict[str, Any]


class EventsPush(CamelModel):
    events: list[EventPush] = Field(min_length=1, max_length=100)


class CountsOut(CamelModel):
    inserted: int
    ignored: int
    dropped: int


class EventOut(CamelModel):
    id: UUID
    device_id: UUID
    site_id: UUID
    type: str
    ts: datetime
    body: dict[str, Any]
    source: str
    received_at: datetime


def _out(e: Event) -> EventOut:
    return EventOut(
        id=e.id,
        device_id=e.device_id,
        site_id=e.site_id,
        type=e.type,
        ts=e.ts,
        body=e.body,
        source=e.source,
        received_at=e.received_at,
    )


@router.post(
    "/devices/{device_id}/events",
    summary="Push up to 100 events for a device (deduplicated by content)",
)
async def push_events(
    device_id: UUID, body: EventsPush, principal: WriteEvents, db: TenantDb
) -> CountsOut:
    tenant_id = tenant_id_of(principal)
    device = await load_device(db, device_id)
    # load_device found the zone live, so the site is known.
    site_id = await db.scalar(select(Zone.site_id).where(Zone.id == device.zone_id))
    if site_id is None:
        raise RuntimeError("a live device's zone has no site")
    try:
        counts = await ingest_events(
            db,
            tenant_id,
            device.id,
            site_id,
            [EventIn(type=e.type, ts=e.ts, body=e.body) for e in body.events],
            source="rest",
            now=datetime.now(UTC),
            strict=True,
        )
    except StrictEventInvalid as exc:
        raise body_error(f"events.{exc.index}.{exc.field}", exc.message) from None
    return CountsOut(inserted=counts.inserted, ignored=counts.ignored, dropped=counts.dropped)


@router.get(
    "/events", response_model=Page[EventOut], summary="List events newest first, with filters"
)
async def list_events(
    principal: ReadTelemetry,
    db: TenantDb,
    params: PageQuery,
    device_id: Annotated[UUID | None, Query(alias="deviceId")] = None,
    site_id: Annotated[UUID | None, Query(alias="siteId")] = None,
    type_: Annotated[EventType | None, Query(alias="type")] = None,
    from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    to: Annotated[AwareDatetime | None, Query()] = None,
) -> Page[EventOut]:
    stmt = select(Event).where(Event.tenant_id == principal.tenant_id)
    if device_id is not None:
        await load_device(db, device_id)  # an unknown or deleted device is a 404
        stmt = stmt.where(Event.device_id == device_id)
    if site_id is not None:
        live = await db.scalar(select(Site.id).where(Site.id == site_id, Site.deleted_at.is_(None)))
        if live is None:
            raise NotFound("Site not found")
        stmt = stmt.where(Event.site_id == site_id)
    if type_ is not None:
        stmt = stmt.where(Event.type == type_)
    if from_ is not None:
        stmt = stmt.where(Event.ts >= utc_instant(from_))
    if to is not None:
        stmt = stmt.where(Event.ts < utc_instant(to))
    # Newest first by event time; the cursor is the last row's ``ts|id``.
    if params.cursor is not None:
        try:
            stamp, sep, ident = decode_cursor(params.cursor).partition("|")
            if not sep:
                raise ValueError("no separator")
            moment = datetime.fromisoformat(stamp)
            if moment.tzinfo is None:
                raise ValueError("naive timestamp")
            after = tuple_(utc_instant(moment), UUID(ident))
        except (ValueError, OverflowError):
            raise invalid_cursor() from None
        stmt = stmt.where(tuple_(Event.ts, Event.id) < after)
    stmt = stmt.order_by(Event.ts.desc(), Event.id.desc()).limit(params.limit + 1)
    rows = list((await db.scalars(stmt)).all())
    next_cursor = None
    if len(rows) > params.limit:
        rows = rows[: params.limit]
        next_cursor = encode_cursor(f"{rows[-1].ts.isoformat()}|{rows[-1].id}")
    return Page[EventOut](items=[_out(e) for e in rows], next_cursor=next_cursor)


@router.get("/events/{event_id}", response_model=EventOut, summary="Read one event")
async def get_event(event_id: UUID, principal: ReadTelemetry, db: TenantDb) -> EventOut:
    event = (
        await db.scalars(
            select(Event).where(Event.tenant_id == principal.tenant_id, Event.id == event_id)
        )
    ).one_or_none()
    if event is None:
        raise NotFound("Event not found")
    return _out(event)
