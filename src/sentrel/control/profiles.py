"""Control profiles (a day's plan of commands for one device type) and zone schedules.

These are the stored definitions the schedule tick evaluates; nothing here sends a command.

Lock order, so a schedule create and a profile delete cannot both succeed: a profile delete
locks the profile row ``FOR UPDATE`` and then looks for live schedules; a schedule create or
re-point reads the profile ``FOR SHARE`` first. A zone is only ever locked after a profile.
"""

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import ConfigDict, Field, TypeAdapter, model_validator
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.routes_device_types import load_device_type
from sentrel.control.models import ControlProfile, ZoneSchedule
from sentrel.control.spec import CommandInvalid, Commands, validate_command
from sentrel.errors import Conflict, NotFound, body_error
from sentrel.hierarchy.routes_zones import load_zone
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page, StorableText

profiles_router = APIRouter(prefix="/control-profiles", tags=["control"])
schedules_router = APIRouter(prefix="/zone-schedules", tags=["control"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
WriteSchedules = Annotated[Principal, Depends(require("schedules:write"))]

MIN_STEPS = 1
MAX_STEPS = 48
_AT = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_NAME_UNIQUE = "uq_control_profiles_tenant_id_name_live"
_ZONE_UNIQUE = "uq_zone_schedules_tenant_id_zone_id_live"

_specs: TypeAdapter[Commands] = TypeAdapter(Commands)


class StepIn(CamelModel):
    model_config = ConfigDict(extra="forbid")

    at: StorableText
    command: StorableText
    params: dict[str, Any] = {}


class StepOut(CamelModel):
    at: str
    command: str
    params: dict[str, Any]


Steps = Annotated[list[StepIn], Field(min_length=MIN_STEPS, max_length=MAX_STEPS)]


class ProfileCreate(CamelModel):
    name: Name
    device_type_id: UUID
    steps: Steps


class ProfileUpdate(CamelPatchModel):
    name: Name | None = None
    steps: Steps | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ProfileOut(CamelModel):
    id: UUID
    name: str
    device_type_id: UUID
    steps: list[StepOut]
    created_at: datetime
    updated_at: datetime


def _profile_out(profile: ControlProfile) -> ProfileOut:
    return ProfileOut(
        id=profile.id,
        name=profile.name,
        device_type_id=profile.device_type_id,
        steps=[StepOut(**s) for s in profile.steps],
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


def _checked_steps(steps: list[StepIn], device_type: DeviceType) -> list[dict[str, Any]]:
    """The steps validated against the type's current commands, normalised, sorted by ``at``."""
    specs = _specs.validate_python(device_type.commands or [])
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for i, step in enumerate(steps):
        if not _AT.fullmatch(step.at):
            raise body_error(f"steps.{i}.at", "must be a time of day as HH:MM, 00:00 to 23:59")
        if step.at in seen:
            raise body_error(f"steps.{i}.at", "each step needs its own time")
        seen.add(step.at)
        try:
            params = validate_command(specs, step.command, step.params)
        except CommandInvalid as exc:
            field = "command" if exc.field == "name" else exc.field
            raise body_error(f"steps.{i}.{field}", exc.message) from None
        out.append({"at": step.at, "command": step.command, "params": params})
    return sorted(out, key=lambda s: s["at"])


async def _load_profile(
    db: AsyncSession, profile_id: UUID, lock: Literal["share", "update"] | None = None
) -> ControlProfile:
    stmt = select(ControlProfile).where(
        ControlProfile.id == profile_id, ControlProfile.deleted_at.is_(None)
    )
    if lock == "share":
        stmt = stmt.with_for_update(read=True)
    elif lock == "update":
        stmt = stmt.with_for_update()
    profile = (await db.scalars(stmt)).one_or_none()
    if profile is None:
        raise NotFound("Control profile not found")
    return profile


async def _flush_profile(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        if _NAME_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("name_taken", "A control profile with that name already exists") from None


@profiles_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ProfileOut,
    summary="Create a control profile: a day's command steps for one device type",
)
async def create_profile(
    body: ProfileCreate, principal: WriteSchedules, db: TenantDb
) -> ProfileOut:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    device_type = await load_device_type(db, body.device_type_id, lock="share")
    profile = ControlProfile(
        tenant_id=principal.tenant_id,
        name=body.name,
        device_type_id=device_type.id,
        steps=_checked_steps(body.steps, device_type),
    )
    db.add(profile)
    await _flush_profile(db)
    return _profile_out(profile)


@profiles_router.get(
    "", response_model=Page[ProfileOut], summary="List the tenant's control profiles"
)
async def list_profiles(
    principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[ProfileOut]:
    stmt = select(ControlProfile).where(
        ControlProfile.tenant_id == principal.tenant_id, ControlProfile.deleted_at.is_(None)
    )
    rows, next_cursor = await paginate(db, stmt, ControlProfile, params)
    return Page[ProfileOut](items=[_profile_out(r) for r in rows], next_cursor=next_cursor)


@profiles_router.get("/{profile_id}", response_model=ProfileOut, summary="Read one control profile")
async def get_profile(profile_id: UUID, principal: ReadHierarchy, db: TenantDb) -> ProfileOut:
    return _profile_out(await _load_profile(db, profile_id))


@profiles_router.patch(
    "/{profile_id}", response_model=ProfileOut, summary="Change a control profile's name or steps"
)
async def update_profile(
    profile_id: UUID, body: ProfileUpdate, principal: WriteSchedules, db: TenantDb
) -> ProfileOut:
    profile = await _load_profile(db, profile_id)
    if body.name is not None:
        profile.name = body.name
    if body.steps is not None:
        device_type = await load_device_type(db, profile.device_type_id, lock="share")
        profile.steps = _checked_steps(body.steps, device_type)
    await _flush_profile(db)
    return _profile_out(profile)


@profiles_router.delete(
    "/{profile_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a control profile"
)
async def delete_profile(profile_id: UUID, principal: WriteSchedules, db: TenantDb) -> Response:
    profile = await _load_profile(db, profile_id, lock="update")
    in_use = await db.scalar(
        select(
            exists().where(ZoneSchedule.profile_id == profile.id, ZoneSchedule.deleted_at.is_(None))
        )
    )
    if in_use:
        raise Conflict("profile_in_use", "A zone schedule still uses this profile")
    profile.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- zone schedules --------------------------------------------------------------------


class ScheduleCreate(CamelModel):
    zone_id: UUID
    profile_id: UUID
    enabled: bool = True


class ScheduleUpdate(CamelPatchModel):
    profile_id: UUID | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ScheduleOut(CamelModel):
    id: UUID
    zone_id: UUID
    profile_id: UUID
    enabled: bool
    last_boundary_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _schedule_out(schedule: ZoneSchedule) -> ScheduleOut:
    return ScheduleOut(
        id=schedule.id,
        zone_id=schedule.zone_id,
        profile_id=schedule.profile_id,
        enabled=schedule.enabled,
        last_boundary_at=schedule.last_boundary_at,
        created_at=schedule.created_at,
        updated_at=schedule.updated_at,
    )


async def _load_schedule(db: AsyncSession, schedule_id: UUID) -> ZoneSchedule:
    stmt = select(ZoneSchedule).where(
        ZoneSchedule.id == schedule_id, ZoneSchedule.deleted_at.is_(None)
    )
    schedule = (await db.scalars(stmt)).one_or_none()
    if schedule is None:
        raise NotFound("Zone schedule not found")
    return schedule


@schedules_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ScheduleOut,
    summary="Point a zone at a control profile",
)
async def create_schedule(
    body: ScheduleCreate, principal: WriteSchedules, db: TenantDb
) -> ScheduleOut:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    profile = await _load_profile(db, body.profile_id, lock="share")
    zone = await load_zone(db, body.zone_id, lock="share")
    schedule = ZoneSchedule(
        tenant_id=principal.tenant_id,
        zone_id=zone.id,
        profile_id=profile.id,
        enabled=body.enabled,
    )
    db.add(schedule)
    try:
        await db.flush()
    except IntegrityError as exc:
        if _ZONE_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("zone_has_schedule", "This zone already has a schedule") from None
    return _schedule_out(schedule)


@schedules_router.get(
    "", response_model=Page[ScheduleOut], summary="List the tenant's zone schedules"
)
async def list_schedules(
    principal: ReadHierarchy,
    db: TenantDb,
    params: PageQuery,
    zone_id: Annotated[UUID | None, Query(alias="zoneId")] = None,
) -> Page[ScheduleOut]:
    stmt = select(ZoneSchedule).where(
        ZoneSchedule.tenant_id == principal.tenant_id, ZoneSchedule.deleted_at.is_(None)
    )
    if zone_id is not None:
        stmt = stmt.where(ZoneSchedule.zone_id == zone_id)
    rows, next_cursor = await paginate(db, stmt, ZoneSchedule, params)
    return Page[ScheduleOut](items=[_schedule_out(r) for r in rows], next_cursor=next_cursor)


@schedules_router.get(
    "/{schedule_id}", response_model=ScheduleOut, summary="Read one zone schedule"
)
async def get_schedule(schedule_id: UUID, principal: ReadHierarchy, db: TenantDb) -> ScheduleOut:
    return _schedule_out(await _load_schedule(db, schedule_id))


@schedules_router.patch(
    "/{schedule_id}",
    response_model=ScheduleOut,
    summary="Re-point or enable/disable a zone schedule",
)
async def update_schedule(
    schedule_id: UUID, body: ScheduleUpdate, principal: WriteSchedules, db: TenantDb
) -> ScheduleOut:
    schedule = await _load_schedule(db, schedule_id)
    if body.profile_id is not None and body.profile_id != schedule.profile_id:
        profile = await _load_profile(db, body.profile_id, lock="share")
        schedule.profile_id = profile.id
        schedule.last_boundary_at = None
    if body.enabled is not None:
        schedule.enabled = body.enabled
    await db.flush()
    return _schedule_out(schedule)


@schedules_router.delete(
    "/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a zone schedule"
)
async def delete_schedule(schedule_id: UUID, principal: WriteSchedules, db: TenantDb) -> Response:
    schedule = await _load_schedule(db, schedule_id)
    schedule.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
