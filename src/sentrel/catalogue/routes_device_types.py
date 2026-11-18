"""Device types: the catalogue of what a device reports."""

from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import TypeAdapter, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.catalogue.decoders import DECODERS
from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import Channels
from sentrel.errors import Conflict, NotFound
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page

router = APIRouter(prefix="/device-types", tags=["device types"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteHierarchy = Annotated[Principal, Depends(require("hierarchy:write"))]

_NAME_UNIQUE = "uq_device_types_tenant_id_name_live"
_channels_adapter: TypeAdapter[Channels] = TypeAdapter(Channels)


def _known_decoder(value: str) -> str:
    if value not in DECODERS:
        raise ValueError(f"unknown decoder; expected one of: {', '.join(sorted(DECODERS))}")
    return value


class DeviceTypeCreate(CamelModel):
    name: Name
    description: str | None = None
    decoder: str = "passthrough"
    channels: Channels

    _decoder = field_validator("decoder")(_known_decoder)


class DeviceTypeUpdate(CamelPatchModel):
    name: Name | None = None
    description: str | None = None
    decoder: str | None = None
    channels: Channels | None = None

    @field_validator("decoder")
    @classmethod
    def _decoder(cls, value: str | None) -> str | None:
        return None if value is None else _known_decoder(value)

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        for field in ("name", "decoder", "channels"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class DeviceTypeOut(CamelModel):
    id: UUID
    name: str
    description: str | None
    decoder: str
    channels: Channels
    created_at: datetime
    updated_at: datetime


def _dump(channels: Channels) -> list[dict[str, object]]:
    return [c.model_dump(by_alias=True) for c in channels]


def _out(device_type: DeviceType) -> DeviceTypeOut:
    return DeviceTypeOut(
        id=device_type.id,
        name=device_type.name,
        description=device_type.description,
        decoder=device_type.decoder,
        channels=_channels_adapter.validate_python(device_type.channels),
        created_at=device_type.created_at,
        updated_at=device_type.updated_at,
    )


async def _load(db: AsyncSession, device_type_id: UUID) -> DeviceType:
    device_type = (
        await db.scalars(
            select(DeviceType).where(
                DeviceType.id == device_type_id, DeviceType.deleted_at.is_(None)
            )
        )
    ).one_or_none()
    if device_type is None:
        raise NotFound("Device type not found")
    return device_type


async def _flush(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        if _NAME_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("name_taken", "A device type with that name already exists") from None


@router.post("", status_code=status.HTTP_201_CREATED, response_model=DeviceTypeOut)
async def create_device_type(
    body: DeviceTypeCreate, principal: WriteHierarchy, db: TenantDb
) -> DeviceTypeOut:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    device_type = DeviceType(
        tenant_id=principal.tenant_id,
        name=body.name,
        description=body.description,
        decoder=body.decoder,
        channels=_dump(body.channels),
    )
    db.add(device_type)
    await _flush(db)
    return _out(device_type)


@router.get("", response_model=Page[DeviceTypeOut])
async def list_device_types(
    principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[DeviceTypeOut]:
    stmt = select(DeviceType).where(
        DeviceType.tenant_id == principal.tenant_id, DeviceType.deleted_at.is_(None)
    )
    rows, next_cursor = await paginate(db, stmt, DeviceType, params)
    return Page[DeviceTypeOut](items=[_out(r) for r in rows], next_cursor=next_cursor)


@router.get("/{device_type_id}", response_model=DeviceTypeOut)
async def get_device_type(
    device_type_id: UUID, principal: ReadHierarchy, db: TenantDb
) -> DeviceTypeOut:
    return _out(await _load(db, device_type_id))


@router.patch("/{device_type_id}", response_model=DeviceTypeOut)
async def update_device_type(
    device_type_id: UUID, body: DeviceTypeUpdate, principal: WriteHierarchy, db: TenantDb
) -> DeviceTypeOut:
    device_type = await _load(db, device_type_id)
    if body.name is not None:
        device_type.name = body.name
    if "description" in body.model_fields_set:
        device_type.description = body.description
    if body.decoder is not None:
        device_type.decoder = body.decoder
    if body.channels is not None:
        device_type.channels = _dump(body.channels)
    await _flush(db)
    return _out(device_type)


@router.delete("/{device_type_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device_type(
    device_type_id: UUID, principal: WriteHierarchy, db: TenantDb
) -> Response:
    device_type = await _load(db, device_type_id)
    device_type.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
