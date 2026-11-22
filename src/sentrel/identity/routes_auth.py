import asyncio
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from sentrel.db.deps import SystemDb
from sentrel.errors import BadRequest, Unauthenticated
from sentrel.identity.deps import CurrentPrincipal
from sentrel.identity.models import Membership, User
from sentrel.identity.passwords import dummy_hash, normalize_email, verify_password
from sentrel.identity.tokens import issue_access_token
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


class MeResponse(CamelModel):
    kind: Literal["user", "service"]
    id: UUID
    tenant: TenantRef | None
    scopes: list[str]
    platform_admin: bool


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
    return MeResponse(
        kind=principal.kind,
        id=principal.id,
        tenant=tenant,
        scopes=sorted(principal.scopes),
        platform_admin=principal.platform_admin,
    )
