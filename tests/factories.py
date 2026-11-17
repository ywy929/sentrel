"""Test data factories. They write through system_session(), the way tenant administration does."""

from sentrel.db.session import system_session
from sentrel.tenancy.models import Tenant


async def make_tenant(slug: str = "acme", name: str | None = None) -> Tenant:
    async with system_session() as s:
        tenant = Tenant(slug=slug, name=name if name is not None else slug.title())
        s.add(tenant)
    return tenant
