"""Request dependencies: who is calling, what they may do, and their tenant's session.

Identity is re-read on every request; nothing is cached. A token or key that was valid when
issued stops working as soon as the user is deleted, the membership removed, the key revoked,
or the tenant deleted. Every credential failure raises the one ``Unauthenticated()``.
"""

from collections.abc import AsyncIterator, Awaitable
from typing import Annotated, Protocol
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.db.session import system_session, tenant_session
from sentrel.errors import BadRequest, Forbidden, NotFound, Unauthenticated
from sentrel.identity.models import Membership, ServicePrincipal, User
from sentrel.identity.principal import PLATFORM_SCOPE, ROLE_SCOPES, SERVICE_SCOPES, Principal
from sentrel.identity.service_keys import KEY_MARKER, hash_key, key_matches, key_prefix
from sentrel.identity.tokens import decode_access_token
from sentrel.logging_json import note_principal
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant

TENANT_HEADER = "X-Sentrel-Tenant"

# Compared against when no key row matches, so a miss costs the same as a wrong secret.
_NO_KEY_HASH = hash_key("sk_00000000_" + "0" * 43)


def bearer_credential(request: Request) -> str:
    header = request.headers.get("authorization")
    if header is None:
        raise Unauthenticated()
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "bearer" or not credential or " " in credential:
        raise Unauthenticated()
    return credential


async def _service_principal(db: AsyncSession, credential: str) -> Principal:
    prefix = key_prefix(credential)
    if prefix is None:
        raise Unauthenticated()
    row = (
        await db.execute(
            select(ServicePrincipal)
            .join(Tenant, Tenant.id == ServicePrincipal.tenant_id)
            .where(
                ServicePrincipal.key_prefix == prefix,
                ServicePrincipal.revoked_at.is_(None),
                Tenant.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    matches = key_matches(credential, row.key_hash if row is not None else _NO_KEY_HASH)
    if row is None or not matches:
        raise Unauthenticated()
    return Principal(
        kind="service",
        id=row.id,
        tenant_id=row.tenant_id,
        # Cut to what a key may hold, whatever the row says: a write path that skipped the
        # create-time check cannot hand a key a people-only scope.
        scopes=frozenset(row.scopes) & SERVICE_SCOPES,
        platform_admin=False,
    )


async def _user_principal(
    db: AsyncSession, user_id: UUID, tenant_id: UUID | None, tenant_slug: str | None
) -> Principal:
    user = (
        await db.scalars(select(User).where(User.id == user_id, User.deleted_at.is_(None)))
    ).one_or_none()
    if user is None:
        raise Unauthenticated()

    if user.is_platform_admin and tenant_slug:
        acting_in = (
            await db.scalars(
                select(Tenant.id).where(Tenant.slug == tenant_slug, Tenant.deleted_at.is_(None))
            )
        ).one_or_none()
        if acting_in is None:
            raise NotFound("Tenant not found")
        return Principal(
            kind="user",
            id=user.id,
            tenant_id=acting_in,
            scopes=ROLE_SCOPES["admin"] | {PLATFORM_SCOPE},
            platform_admin=True,
        )

    platform = frozenset({PLATFORM_SCOPE}) if user.is_platform_admin else frozenset()
    if tenant_id is None:
        if not user.is_platform_admin:
            raise Unauthenticated()
        return Principal(
            kind="user", id=user.id, tenant_id=None, scopes=platform, platform_admin=True
        )

    role = (
        await db.scalars(
            select(Membership.role)
            .join(Tenant, Tenant.id == Membership.tenant_id)
            .where(
                Membership.user_id == user.id,
                Membership.tenant_id == tenant_id,
                Tenant.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if role is None:
        raise Unauthenticated()
    return Principal(
        kind="user",
        id=user.id,
        tenant_id=tenant_id,
        scopes=ROLE_SCOPES[role] | platform,
        platform_admin=user.is_platform_admin,
    )


async def current_principal(request: Request) -> Principal:
    """Resolve ``Authorization: Bearer <token or service key>`` to a ``Principal``, and name
    it in the request's access line.

    The lookups run in one short, read-only system-scope transaction, separate from the
    handler's own session. ``X-Sentrel-Tenant`` is honoured only for platform admins.
    """
    credential = bearer_credential(request)
    if credential.startswith(KEY_MARKER):
        async with system_session() as db:
            principal = await _service_principal(db, credential)
    else:
        settings: Settings = request.app.state.settings
        claims = decode_access_token(credential, settings)
        async with system_session() as db:
            principal = await _user_principal(
                db, claims.user_id, claims.tenant_id, request.headers.get(TENANT_HEADER)
            )
    note_principal(principal.kind, principal.id)
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


class ScopedDependency(Protocol):
    """A dependency that checks one scope, and records which one for route introspection."""

    __sentrel_scope__: str

    def __call__(self, principal: Principal) -> Awaitable[Principal]: ...


def _tenant_required() -> BadRequest:
    return BadRequest(
        "tenant_required",
        f"This request acts inside a tenant; platform admins choose one with {TENANT_HEADER}",
    )


def tenant_id_of(principal: Principal) -> UUID:
    """The caller's tenant id; ``tenant_required`` if there is none.

    Routes behind ``require`` or ``TenantDb`` are refused before this runs, so here it only
    narrows the type.
    """
    if principal.tenant_id is None:
        raise _tenant_required()
    return principal.tenant_id


def require(scope: str) -> ScopedDependency:
    """A dependency returning the caller's ``Principal``; ``Forbidden`` if it lacks ``scope``."""

    async def dependency(principal: CurrentPrincipal) -> Principal:
        if principal.platform_admin and principal.tenant_id is None and scope != PLATFORM_SCOPE:
            # A tenantless platform admin holds no tenant scopes; say what is missing, not 403.
            raise _tenant_required()
        if scope not in principal.scopes:
            raise Forbidden(f"Missing permission: {scope}")
        return principal

    dependency.__dict__["__sentrel_scope__"] = scope
    return dependency  # type: ignore[return-value]


async def tenant_db(principal: CurrentPrincipal) -> AsyncIterator[AsyncSession]:
    """One transaction in the caller's tenant: commits after the handler, rolls back on error."""
    if principal.tenant_id is None:
        raise _tenant_required()
    async with tenant_session(principal.tenant_id) as session:
        yield session


# scope="function": commit before the response is sent, as with SystemDb.
TenantDb = Annotated[AsyncSession, Depends(tenant_db, scope="function")]
