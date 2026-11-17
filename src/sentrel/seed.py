"""Demo data: two cold-chain tenants with sites, zones and users.

Idempotent by natural key (tenant slug, user email, site slug within a tenant, zone name within
a site): each row is looked up and created only when missing, never updated. Everything runs in
one system-scope transaction, so a failure leaves nothing half-seeded.
"""

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.hierarchy.models import Site, Zone
from sentrel.identity.models import Membership, User
from sentrel.identity.passwords import hash_password, normalize_email
from sentrel.tenancy.models import Tenant

PLATFORM_ADMIN_EMAIL = "platform@sentrel.example"

# tenant slug -> (name, [(site slug, site name, timezone, [zone names])])
DEMO: dict[str, tuple[str, list[tuple[str, str, str, list[str]]]]] = {
    "northwind-cold": (
        "Northwind Cold Storage",
        [
            (
                "quayside-hub",
                "Quayside Hub",
                "Europe/London",
                ["Blast Freezer 1", "Chiller Hall A", "Dispatch Dock"],
            ),
            (
                "ridge-depot",
                "Ridge Depot",
                "Europe/London",
                ["Deep Freeze Vault", "Produce Chiller", "Receiving Bay"],
            ),
        ],
    ),
    "harbour-foods": (
        "Harbour Foods Distribution",
        [
            (
                "bayfront-warehouse",
                "Bayfront Warehouse",
                "Asia/Singapore",
                ["Seafood Freezer", "Dairy Chiller", "Staging Area"],
            ),
            (
                "junction-crossdock",
                "Junction Cross-dock",
                "Asia/Singapore",
                ["Frozen Transit Bay", "Chilled Transit Bay", "Pallet Wrap Room"],
            ),
        ],
    ),
}


@dataclass
class SeedSummary:
    created: dict[str, int] = field(
        default_factory=lambda: {"tenants": 0, "sites": 0, "zones": 0, "users": 0, "memberships": 0}
    )
    sign_ins: list[str] = field(default_factory=list)


async def _get_or_create_user(
    session: AsyncSession,
    summary: SeedSummary,
    email: str,
    password: str,
    display_name: str,
    platform_admin: bool = False,
) -> User:
    email = normalize_email(email)
    summary.sign_ins.append(email)
    user = (
        await session.scalars(select(User).where(User.email == email, User.deleted_at.is_(None)))
    ).one_or_none()
    if user is None:
        user = User(
            email=email,
            password_hash=hash_password(password),
            display_name=display_name,
            is_platform_admin=platform_admin,
        )
        session.add(user)
        await session.flush()
        summary.created["users"] += 1
    return user


async def _ensure_membership(
    session: AsyncSession, summary: SeedSummary, tenant: Tenant, user: User, role: str
) -> None:
    exists = (
        await session.scalars(
            select(Membership.id).where(
                Membership.tenant_id == tenant.id, Membership.user_id == user.id
            )
        )
    ).first()
    if exists is None:
        session.add(Membership(tenant_id=tenant.id, user_id=user.id, role=role))
        summary.created["memberships"] += 1


async def seed_demo(session: AsyncSession, password: str) -> SeedSummary:
    """Create whatever demo data is missing, in ``session`` (system scope). Never updates."""
    summary = SeedSummary()
    await _get_or_create_user(
        session, summary, PLATFORM_ADMIN_EMAIL, password, "Platform Admin", platform_admin=True
    )

    for slug, (tenant_name, sites) in DEMO.items():
        tenant = (
            await session.scalars(
                select(Tenant).where(Tenant.slug == slug, Tenant.deleted_at.is_(None))
            )
        ).one_or_none()
        if tenant is None:
            tenant = Tenant(slug=slug, name=tenant_name)
            session.add(tenant)
            await session.flush()
            summary.created["tenants"] += 1

        for role in ("admin", "viewer"):
            user = await _get_or_create_user(
                session, summary, f"{role}@{slug}.example", password, f"{tenant_name} {role}"
            )
            await _ensure_membership(session, summary, tenant, user, role)

        for site_slug, site_name, timezone, zone_names in sites:
            site = (
                await session.scalars(
                    select(Site).where(
                        Site.tenant_id == tenant.id,
                        Site.slug == site_slug,
                        Site.deleted_at.is_(None),
                    )
                )
            ).one_or_none()
            if site is None:
                site = Site(tenant_id=tenant.id, slug=site_slug, name=site_name, timezone=timezone)
                session.add(site)
                await session.flush()
                summary.created["sites"] += 1
            for zone_name in zone_names:
                zone = (
                    await session.scalars(
                        select(Zone.id).where(
                            Zone.site_id == site.id,
                            func.lower(Zone.name) == zone_name.lower(),
                            Zone.deleted_at.is_(None),
                        )
                    )
                ).first()
                if zone is None:
                    session.add(Zone(tenant_id=tenant.id, site_id=site.id, name=zone_name))
                    summary.created["zones"] += 1
    await session.flush()
    return summary
