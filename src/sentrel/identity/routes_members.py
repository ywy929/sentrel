"""Member management: who belongs to the caller's tenant, and in which role."""

import asyncio
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.errors import Conflict, NotFound
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.models import Membership, User
from sentrel.identity.passwords import hash_password, normalize_email, validate_new_password
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Page

router = APIRouter(prefix="/members", tags=["members"])

ManageMembers = Annotated[Principal, Depends(require("members:manage"))]

Role = Literal["admin", "operator", "viewer"]
_MEMBERSHIP_UNIQUE = "uq_memberships_tenant_id_user_id"


class MemberCreate(CamelModel):
    email: str = Field(min_length=3, max_length=320)
    role: Role
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    password: str | None = Field(default=None, max_length=1024)


class MemberUpdate(CamelPatchModel):
    role: Role


class MemberOut(CamelModel):
    id: UUID
    user_id: UUID
    email: str
    display_name: str
    role: Role


def _out(member: Membership, user: User) -> MemberOut:
    return MemberOut(
        id=member.id,
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=member.role,
    )


def _missing(field: str) -> RequestValidationError:
    return RequestValidationError(
        [
            {
                "type": "missing",
                "loc": ("body", field),
                "msg": f"Field required for a new user: {field}",
                "input": None,
            }
        ]
    )


def _already_member() -> Conflict:
    return Conflict("already_member", "That user is already a member of this tenant")


async def _load(db: AsyncSession, member_id: UUID) -> tuple[Membership, User]:
    row = (
        await db.execute(
            select(Membership, User)
            .join(User, User.id == Membership.user_id)
            .where(Membership.id == member_id, User.deleted_at.is_(None))
        )
    ).one_or_none()
    if row is None:
        raise NotFound("Member not found")
    return row[0], row[1]


async def _guard_last_admin(db: AsyncSession, member: Membership) -> None:
    """Lock the tenant's admins (RLS limits the rows to it); refuse to touch the last one."""
    admin_ids = (
        await db.scalars(select(Membership.id).where(Membership.role == "admin").with_for_update())
    ).all()
    if member.id in admin_ids and len(admin_ids) == 1:
        raise Conflict("last_admin", "A tenant must keep at least one admin")


@router.post("", status_code=status.HTTP_201_CREATED, response_model=MemberOut)
async def add_member(body: MemberCreate, principal: ManageMembers, db: TenantDb) -> MemberOut:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    email = normalize_email(body.email)
    user = (
        await db.scalars(select(User).where(User.email == email, User.deleted_at.is_(None)))
    ).one_or_none()
    if user is None:
        if body.display_name is None:
            raise _missing("displayName")
        if body.password is None:
            raise _missing("password")
        validate_new_password(body.password)
        password_hash = await asyncio.to_thread(hash_password, body.password)
        user = User(email=email, password_hash=password_hash, display_name=body.display_name)
        db.add(user)
        await db.flush()
    else:
        existing = await db.scalars(
            select(Membership.id).where(
                Membership.tenant_id == principal.tenant_id, Membership.user_id == user.id
            )
        )
        if existing.one_or_none() is not None:
            raise _already_member()

    member = Membership(tenant_id=principal.tenant_id, user_id=user.id, role=body.role)
    db.add(member)
    try:
        await db.flush()
    except IntegrityError as exc:
        if _MEMBERSHIP_UNIQUE not in str(exc.orig):
            raise
        raise _already_member() from None
    return _out(member, user)


@router.get("", response_model=Page[MemberOut])
async def list_members(
    principal: ManageMembers, db: TenantDb, params: PageQuery
) -> Page[MemberOut]:
    stmt = (
        select(Membership)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == principal.tenant_id, User.deleted_at.is_(None))
    )
    members, next_cursor = await paginate(db, stmt, Membership, params)
    users = {
        u.id: u
        for u in await db.scalars(
            select(User).where(User.id.in_([m.user_id for m in members]), User.deleted_at.is_(None))
        )
    }
    return Page[MemberOut](
        items=[_out(m, users[m.user_id]) for m in members], next_cursor=next_cursor
    )


@router.patch("/{member_id}", response_model=MemberOut)
async def change_role(
    member_id: UUID, body: MemberUpdate, principal: ManageMembers, db: TenantDb
) -> MemberOut:
    member, user = await _load(db, member_id)
    if member.role == "admin" and body.role != "admin":
        await _guard_last_admin(db, member)
    member.role = body.role
    await db.flush()
    return _out(member, user)


@router.delete("/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(member_id: UUID, principal: ManageMembers, db: TenantDb) -> Response:
    member, _ = await _load(db, member_id)
    if member.role == "admin":
        await _guard_last_admin(db, member)
    await db.execute(delete(Membership).where(Membership.id == member.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
