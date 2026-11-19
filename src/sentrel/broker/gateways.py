"""Finding the gateway behind a broker identity: the authentication and push routes share it."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.devices.models import Gateway
from sentrel.hierarchy.models import Site
from sentrel.tenancy.models import Tenant


async def find_live_broker_gateway(db: AsyncSession, gateway_id: UUID) -> Gateway | None:
    """The gateway with this id if it is live, uses the ``broker`` transport, and its site and
    tenant are live; otherwise ``None``.

    ``db`` is a ``system_session()``: the caller does not know the gateway's tenant yet.
    """
    return (
        await db.scalars(
            select(Gateway)
            .join(Site, Site.id == Gateway.site_id)
            .join(Tenant, Tenant.id == Gateway.tenant_id)
            .where(
                Gateway.id == gateway_id,
                Gateway.transport == "broker",
                Gateway.deleted_at.is_(None),
                Site.deleted_at.is_(None),
                Tenant.deleted_at.is_(None),
            )
        )
    ).one_or_none()
