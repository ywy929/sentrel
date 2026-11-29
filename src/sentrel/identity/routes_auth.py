import asyncio
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.db.deps import SystemDb
from sentrel.errors import BadRequest, Conflict, Forbidden, Unauthenticated
from sentrel.identity.deps import CurrentPrincipal
from sentrel.identity.models import Membership, User
from sentrel.identity.passwords import dummy_hash, normalize_email, verify_password
from sentrel.identity.tokens import decode_access_token, issue_access_token
from sentrel.schemas import CamelModel, StorableText
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant

router = APIRouter(prefix="/auth", tags=["auth"])


MAX_PASSWORD_LENGTH = 1024  # bounds the argon2 work an unauthenticated body can demand


class LoginRequest(CamelModel):
    email: StorableText
    password: Annotated[StorableText, Field(max_length=MAX_PASSWORD_LENGTH)]
    tenant: StorableText | None = None


class TenantRef(BaseModel):
    id: UUID
    slug: str


class LoginResponse(CamelModel):
    access_token: str
    expires_in: int
    tenant: TenantRef | None


@router.post(
    "/login",
    response_model=LoginResponse,
    response_model_by_alias=True,
    summary="Sign in with email and password; returns an access token",
)
async def login(body: LoginRequest, request: Request, db: SystemDb) -> LoginResponse:
    settings: Settings = request.app.state.settings
    email = normalize_email(body.email)

    user = (
        await db.scalars(select(User).where(User.email == email, User.deleted_at.is_(None)))
    ).one_or_none()
    # Unknown email still pays for one verification, so timing does not reveal it. The dummy
    # hash is computed (once) in a worker thread too: no hashing ever runs on the event loop.
    stored_hash = user.password_hash if user is not None else await asyncio.to_thread(dummy_hash)
    verified = await asyncio.to_thread(verify_password, body.password, stored_hash)
    if user is None or not verified:
        raise Unauthenticated()

    memberships = (
        await db.execute(
            select(Tenant.id, Tenant.slug)
            .join(Membership, Membership.tenant_id == Tenant.id)
            .where(Membership.user_id == user.id, Tenant.deleted_at.is_(None))
            .order_by(Tenant.slug)
        )
    ).all()

    chosen: TenantRef | None
    if body.tenant is not None:
        match = [m for m in memberships if m.slug == body.tenant]
        if not match:
            raise Unauthenticated()
        chosen = TenantRef(id=match[0].id, slug=match[0].slug)
    elif len(memberships) == 1:
        chosen = TenantRef(id=memberships[0].id, slug=memberships[0].slug)
    elif len(memberships) > 1:
        raise BadRequest(
            "tenant_required",
            "This account belongs to several tenants; choose one",
            {"tenants": [m.slug for m in memberships]},
        )
    elif user.is_platform_admin:
        chosen = None
    else:
        raise Unauthenticated()

    token, expires_in = issue_access_token(
        user_id=user.id, tenant_id=chosen.id if chosen else None, settings=settings
    )
    return LoginResponse(access_token=token, expires_in=expires_in, tenant=chosen)


class TenantMembership(CamelModel):
    id: UUID
    slug: str
    name: str
    role: str


class MeResponse(CamelModel):
    kind: Literal["user", "service"]
    id: UUID
    tenant: TenantRef | None
    scopes: list[str]
    platform_admin: bool
    # The user's role in the token's tenant; null for a service key or a tenantless admin.
    role: str | None
    # Every live tenant the user belongs to, for a tenant switcher; empty for a service key.
    tenants: list[TenantMembership]


@router.get(
    "/me",
    response_model=MeResponse,
    summary="Show the calling principal: its kind, tenant and scopes",
)
async def me(principal: CurrentPrincipal, db: SystemDb) -> MeResponse:
    """The caller as the server sees them. Needs a valid credential, but no scope."""
    tenant: TenantRef | None = None
    if principal.tenant_id is not None:
        row = (
            await db.execute(
                select(Tenant.id, Tenant.slug).where(
                    Tenant.id == principal.tenant_id, Tenant.deleted_at.is_(None)
                )
            )
        ).one_or_none()
        if row is None:  # deleted between resolving the principal and now
            raise Unauthenticated()
        tenant = TenantRef(id=row.id, slug=row.slug)
    tenants = await _memberships(db, principal.id) if principal.kind == "user" else []
    role = next((m.role for m in tenants if tenant is not None and m.id == tenant.id), None)
    return MeResponse(
        kind=principal.kind,
        id=principal.id,
        tenant=tenant,
        scopes=sorted(principal.scopes),
        platform_admin=principal.platform_admin,
        role=role,
        tenants=tenants,
    )


async def _memberships(db: AsyncSession, user_id: UUID) -> list[TenantMembership]:
    rows = (
        await db.execute(
            select(Tenant.id, Tenant.slug, Tenant.name, Membership.role)
            .join(Membership, Membership.tenant_id == Tenant.id)
            .where(Membership.user_id == user_id, Tenant.deleted_at.is_(None))
            .order_by(Tenant.slug)
        )
    ).all()
    return [TenantMembership(id=r.id, slug=r.slug, name=r.name, role=r.role) for r in rows]


class SwitchRequest(CamelModel):
    tenant: StorableText


@router.post(
    "/switch",
    response_model=LoginResponse,
    response_model_by_alias=True,
    summary="Issue a token for another tenant the caller belongs to",
)
async def switch(
    body: SwitchRequest, principal: CurrentPrincipal, request: Request, db: SystemDb
) -> LoginResponse:
    """A user moves between their tenants without signing in again. A tenant they do not
    belong to, or one deleted, is the same 401 as a wrong password: it reveals nothing.

    The new token keeps the presented token's expiry, so a switch never extends a session;
    switching to the tenant the token is already for is refused."""
    if principal.kind != "user":
        raise Forbidden("Only a signed-in user can switch tenants")
    settings: Settings = request.app.state.settings
    match = [m for m in await _memberships(db, principal.id) if m.slug == body.tenant]
    if not match:
        raise Unauthenticated()
    if match[0].id == principal.tenant_id:
        raise Conflict("same_tenant", "The token is already for this tenant")
    # The principal came from this bearer token (a user's), so it decodes.
    presented = request.headers["authorization"].split(" ", 1)[1].strip()
    token, expires_in = issue_access_token(
        user_id=principal.id,
        tenant_id=match[0].id,
        settings=settings,
        expires_at=decode_access_token(presented, settings).expires_at,
    )
    return LoginResponse(
        access_token=token,
        expires_in=expires_in,
        tenant=TenantRef(id=match[0].id, slug=match[0].slug),
    )
