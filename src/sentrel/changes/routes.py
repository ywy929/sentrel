"""The change history read, and setting and clearing sensor flags."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status
from sqlalchemy import select

from sentrel.changes.models import Change, ChannelFlag
from sentrel.changes.record import record
from sentrel.changes.schemas import Actor, FlagOut, flag_out
from sentrel.devices.models import Channel
from sentrel.devices.routes_devices import load_device, site_of_device
from sentrel.errors import NotFound, ValidationFailed
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, Note, Page, StorableText

router = APIRouter(tags=["changes"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]


class ChangeOut(CamelModel):
    id: UUID
    entity: Literal["device", "device_type", "site", "channel_flag"]
    entity_id: UUID
    field: str
    before: Any
    after: Any
    note: str | None
    actor: Actor
    at: datetime


class FlagSet(CamelModel):
    state: Literal["faulty", "uncalibrated"]
    note: Note | None = None


@router.get(
    "/changes",
    response_model=Page[ChangeOut],
    summary="List recorded changes to a site, a device or a device type, newest first",
)
async def list_changes(
    principal: ReadHierarchy,
    db: TenantDb,
    params: PageQuery,
    site_id: Annotated[UUID | None, Query(alias="siteId")] = None,
    device_id: Annotated[UUID | None, Query(alias="deviceId")] = None,
    device_type_id: Annotated[UUID | None, Query(alias="deviceTypeId")] = None,
) -> Page[ChangeOut]:
    if site_id is None and device_id is None and device_type_id is None:
        raise ValidationFailed(
            [
                {
                    "type": "missing",
                    "loc": ["query", "siteId"],
                    "msg": "give siteId, deviceId or deviceTypeId",
                }
            ]
        )
    stmt = select(Change)
    if site_id is not None:
        stmt = stmt.where(Change.site_id == site_id)
    if device_id is not None:
        stmt = stmt.where(
            Change.entity.in_(("device", "channel_flag")), Change.entity_id == device_id
        )
    if device_type_id is not None:
        stmt = stmt.where(Change.entity == "device_type", Change.entity_id == device_type_id)
    rows, next_cursor = await paginate(db, stmt, Change, params, newest_first=True)
    return Page[ChangeOut](
        items=[
            ChangeOut(
                id=c.id,
                entity=c.entity,
                entity_id=c.entity_id,
                field=c.field,
                before=c.before,
                after=c.after,
                note=c.note,
                actor=Actor(id=c.actor_id, kind=c.actor_kind),
                at=c.created_at,
            )
            for c in rows
        ],
        next_cursor=next_cursor,
    )


@router.put(
    "/devices/{device_id}/flags/{channel_key}",
    response_model=FlagOut,
    summary="Report one of a device's channels as faulty or uncalibrated, or change that flag",
)
async def put_flag(
    device_id: UUID,
    channel_key: Annotated[StorableText, Path()],
    body: FlagSet,
    principal: WriteHierarchy,
    db: TenantDb,
) -> FlagOut:
    device = await load_device(db, device_id, lock="update")
    has_channel = await db.scalar(
        select(Channel.id).where(Channel.device_id == device.id, Channel.key == channel_key)
    )
    flag = await db.get(ChannelFlag, (device.tenant_id, device.id, channel_key))
    if has_channel is None and flag is None:
        raise NotFound("Channel not found")
    if flag is not None and (flag.state, flag.note) == (body.state, body.note):
        return flag_out(flag)
    record(
        db,
        principal,
        entity="channel_flag",
        entity_id=device.id,
        site_id=await site_of_device(db, device),
        field=channel_key,
        before=None if flag is None else flag.state,
        after=body.state,
        note=body.note,
        always=True,
    )
    if flag is None:
        flag = ChannelFlag(tenant_id=device.tenant_id, device_id=device.id, channel_key=channel_key)
        db.add(flag)
    flag.state = body.state
    flag.note = body.note
    flag.set_by_id = principal.id
    flag.set_by_kind = principal.kind
    flag.set_at = datetime.now(UTC)
    await db.flush()
    return flag_out(flag)


@router.delete(
    "/devices/{device_id}/flags/{channel_key}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Clear the flag on one of a device's channels",
)
async def delete_flag(
    device_id: UUID,
    channel_key: Annotated[StorableText, Path()],
    principal: WriteHierarchy,
    db: TenantDb,
) -> Response:
    device = await load_device(db, device_id, lock="update")
    flag = await db.get(ChannelFlag, (device.tenant_id, device.id, channel_key))
    if flag is None:
        raise NotFound("Flag not found")
    record(
        db,
        principal,
        entity="channel_flag",
        entity_id=device.id,
        site_id=await site_of_device(db, device),
        field=channel_key,
        before=flag.state,
        after=None,
    )
    await db.delete(flag)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
