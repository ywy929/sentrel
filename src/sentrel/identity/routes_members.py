"""Member management: who belongs to the caller's tenant, and in which role."""

import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import AfterValidator, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.errors import Conflict, NotFound
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.models import Membership, Role, User
from sentrel.identity.passwords import (
    hash_password,
    is_valid_email,
    normalize_email,
    validate_new_password,
)
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate_rows
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page, StorableText, storable_text

router = APIRouter(prefix="/members", tags=["members"])

ManageMembers = Annotated[Principal, Depends(require("members:manage"))]

_MEMBERSHIP_UNIQUE = "uq_memberships_tenant_id_user_id"


def _email(raw: str) -> str:
    email = normalize_email(storable_text(raw))
    if not is_valid_email(email):
        raise ValueError("not a valid email address")
    return email


Email = Annotated[str, AfterValidator(_email)]
"""An email in a request body: normalized, then checked with ``is_valid_email``."""


class MemberCreate(CamelModel):
    email: Email
    role: Role
    display_name: Name | None = None
    password: Annotated[StorableText, Field(max_length=1024)] | None = None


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


async def _lock_admins_and(db: AsyncSession, member_id: UUID) -> frozenset[UUID]:
    """Lock the tenant's admin memberships and the target, in id order; return the admin ids.

    One statement, ``ORDER BY id ... FOR UPDATE``, so every request that writes a role locks
    rows in the same order and two of them can only queue, never deadlock. RLS limits the
    rows to the tenant. It runs before the target is read, so the role decided on is the
    locked one; after waiting, Postgres re-reads each row, so the second of two requests
    sees the first's committed result.
    """
    rows = await db.execute(
        select(Membership.id, Membership.role)
        .where(or_(Membership.role == "admin", Membership.id == member_id))
        .order_by(Membership.id)
        .with_for_update()
    )
    return frozenset(row_id for row_id, role in rows.all() if role == "admin")


def _refuse_last_admin(admin_ids: frozenset[UUID], member: Membership) -> None:
    if member.id in admin_ids and len(admin_ids) == 1:
        raise Conflict("last_admin", "A tenant must keep at least one admin")


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=MemberOut,
    summary="Add a user to the tenant with a role",
)
async def add_member(body: MemberCreate, principal: ManageMembers, db: TenantDb) -> MemberOut:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    email = body.email  # already normalised by the Email type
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


@router.get("", response_model=Page[MemberOut], summary="List the tenant's members and their roles")
async def list_members(
    principal: ManageMembers, db: TenantDb, params: PageQuery
) -> Page[MemberOut]:
    # One statement: a user deleted mid-request is either in this snapshot or not, never half.
    stmt = (
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == principal.tenant_id, User.deleted_at.is_(None))
    )
    rows, next_cursor = await paginate_rows(db, stmt, Membership, params)
    return Page[MemberOut](items=[_out(m, u) for m, u in rows], next_cursor=next_cursor)


@router.patch("/{member_id}", response_model=MemberOut, summary="Change a member's role")
async def change_role(
    member_id: UUID, body: MemberUpdate, principal: ManageMembers, db: TenantDb
) -> MemberOut:
    # Promotions lock too: every writer of admin rows takes the same id-ordered lock.
    admin_ids = await _lock_admins_and(db, member_id)
    member, user = await _load(db, member_id)  # 404 when the target is not visible
    if body.role != "admin":
        _refuse_last_admin(admin_ids, member)
    member.role = body.role  # admin -> admin changes nothing, so the ORM issues no UPDATE
    await db.flush()
    return _out(member, user)


@router.delete(
    "/{member_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a member from the tenant",
)
async def remove_member(member_id: UUID, principal: ManageMembers, db: TenantDb) -> Response:
    admin_ids = await _lock_admins_and(db, member_id)
    member, _ = await _load(db, member_id)  # 404 when the target is not visible
    _refuse_last_admin(admin_ids, member)
    await db.execute(delete(Membership).where(Membership.id == member.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
