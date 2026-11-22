"""Device commands: issue one, list them, read one."""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import Field
from sqlalchemy import select

from sentrel.control.commands import CommandRecord, PrincipalIssuer, UserIssuer, issue_command
from sentrel.control.models import Command, CommandStatus
from sentrel.devices.models import Transport
from sentrel.errors import NotFound
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, Page, StorableText

router = APIRouter(tags=["control"])

WriteCommands = Annotated[Principal, Depends(require("commands:write"))]
ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]


class CommandCreate(CamelModel):
    name: Annotated[StorableText, Field(max_length=100)]
    params: dict[str, Any] = {}


class CommandOut(CamelModel):
    id: UUID
    device_id: UUID
    site_id: UUID
    name: str
    params: dict[str, Any]
    transport: Transport
    status: CommandStatus
    retryable: bool | None
    error: dict[str, Any] | None
    vendor_ref: str | None
    issued_by_user_id: UUID | None
    issued_by_principal_id: UUID | None
    schedule_id: UUID | None
    created_at: datetime
    finished_at: datetime | None


def _out(c: Command | CommandRecord) -> CommandOut:
    return CommandOut(
        id=c.id,
        device_id=c.device_id,
        site_id=c.site_id,
        name=c.name,
        params=c.params,
        transport=c.transport,
        status=c.status,
        retryable=c.retryable,
        error=c.error,
        vendor_ref=c.vendor_ref,
        issued_by_user_id=c.issued_by_user_id,
        issued_by_principal_id=c.issued_by_principal_id,
        schedule_id=c.schedule_id,
        created_at=c.created_at,
        finished_at=c.finished_at,
    )


@router.post(
    "/devices/{device_id}/commands",
    status_code=status.HTTP_201_CREATED,
    response_model=CommandOut,
    summary="Send a command to a device; answers dispatched or rejected",
)
async def post_command(
    device_id: UUID, body: CommandCreate, principal: WriteCommands, request: Request
) -> CommandOut:
    """Issue a command and answer with its final status, ``dispatched`` or ``rejected``.

    No request transaction wraps this: ``issue_command`` opens its own short sessions, so
    none is open while the command is sent.
    """
    assert principal.tenant_id is not None  # `require` refuses a tenantless caller
    issuer = UserIssuer(principal.id) if principal.kind == "user" else PrincipalIssuer(principal.id)
    record = await issue_command(
        principal.tenant_id,
        device_id,
        body.name,
        body.params,
        issuer=issuer,
        senders=request.app.state.senders,
        now=datetime.now(UTC),
    )
    return _out(record)


@router.get(
    "/commands",
    response_model=Page[CommandOut],
    summary="List commands, filtered by device, site or status",
)
async def list_commands(
    principal: ReadHierarchy,
    db: TenantDb,
    params: PageQuery,
    device_id: Annotated[UUID | None, Query(alias="deviceId")] = None,
    site_id: Annotated[UUID | None, Query(alias="siteId")] = None,
    status_: Annotated[CommandStatus | None, Query(alias="status")] = None,
) -> Page[CommandOut]:
    stmt = select(Command).where(Command.tenant_id == principal.tenant_id)
    if device_id is not None:
        stmt = stmt.where(Command.device_id == device_id)
    if site_id is not None:
        stmt = stmt.where(Command.site_id == site_id)
    if status_ is not None:
        stmt = stmt.where(Command.status == status_)
    rows, next_cursor = await paginate(db, stmt, Command, params, newest_first=True)
    return Page[CommandOut](items=[_out(c) for c in rows], next_cursor=next_cursor)


@router.get(
    "/commands/{command_id}", response_model=CommandOut, summary="Read one command and its outcome"
)
async def get_command(command_id: UUID, principal: ReadHierarchy, db: TenantDb) -> CommandOut:
    command = (await db.scalars(select(Command).where(Command.id == command_id))).one_or_none()
    if command is None:
        raise NotFound("Command not found")
    return _out(command)
