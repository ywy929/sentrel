"""Transaction-scoped sessions carrying the row-level security context.

Each helper opens exactly one transaction, sets the context with ``set_config(..., true)``
(local to that transaction, so it can never leak to the next user of a pooled connection),
commits when the block exits cleanly and rolls back when it raises. Callers never commit.

A session opened any other way has no ``app.scope`` and sees zero rows of any
tenant-scoped table, and cannot write to one.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.db.engine import get_engine

_TENANT_CONTEXT = text(
    "SELECT set_config('app.scope','tenant',true), set_config('app.tenant_id', :tid, true)"
)
_SYSTEM_CONTEXT = text("SELECT set_config('app.scope','system',true)")


@asynccontextmanager
async def _transaction() -> AsyncIterator[AsyncSession]:
    async with AsyncSession(get_engine(), expire_on_commit=False) as session, session.begin():
        yield session


@asynccontextmanager
async def tenant_session(tenant_id: UUID) -> AsyncIterator[AsyncSession]:
    """One transaction that can see and write only ``tenant_id``'s rows."""
    async with _transaction() as session:
        await session.execute(_TENANT_CONTEXT, {"tid": str(tenant_id)})
        yield session


@asynccontextmanager
async def system_session() -> AsyncIterator[AsyncSession]:
    """One transaction that sees every tenant's rows.

    Only for the identity module, the CLI, tenant administration, the broker
    authentication route (the connecting client has no tenant yet; finding the gateway's
    tenant is the point of the lookup), and the broker push route's gateway lookup (a
    message names only its gateway; the tenant session for everything else is opened with
    the tenant that lookup finds), the alarm sweep's list of live tenants (it runs for
    every tenant and no request names one; each tenant is then swept in its own tenant
    sessions), the vendor pull's list of live tenants (likewise: each tenant's
    integrations and gateways are then pulled in its own tenant sessions), and the control
    tick's list of live tenants (likewise: each tenant's schedules, commands and write locks
    are then read and written in its own tenant sessions). The MCP doors' service-key lookup
    is part of the identity module's: it reuses that lookup.
    """
    async with _transaction() as session:
        await session.execute(_SYSTEM_CONTEXT)
        yield session
