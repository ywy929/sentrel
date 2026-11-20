"""Test data factories. They write through system_session(), the way tenant administration does."""

from uuid import UUID

from pydantic import TypeAdapter

from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import ChannelSpec
from sentrel.db.session import system_session
from sentrel.devices.channels import create_channels
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Site, Zone
from sentrel.identity.models import Membership, ServicePrincipal, User
from sentrel.identity.passwords import hash_password, normalize_email
from sentrel.identity.service_keys import generate_key
from sentrel.tenancy.models import Tenant
from sentrel.vendors.models import VendorIntegration


async def make_tenant(slug: str = "acme", name: str | None = None) -> Tenant:
    async with system_session() as s:
        tenant = Tenant(slug=slug, name=name if name is not None else slug.title())
        s.add(tenant)
    return tenant


async def add_membership(user: User, tenant: Tenant, role: str = "viewer") -> Membership:
    async with system_session() as s:
        membership = Membership(tenant_id=tenant.id, user_id=user.id, role=role)
        s.add(membership)
    return membership


async def make_user(
    email: str,
    password: str = "correct horse",
    *,
    tenant: Tenant | None = None,
    role: str | None = None,
    platform_admin: bool = False,
) -> User:
    """Create a user; with ``tenant`` also a membership (role defaults to ``admin``)."""
    async with system_session() as s:
        user = User(
            email=normalize_email(email),
            password_hash=hash_password(password),
            display_name=email.split("@")[0],
            is_platform_admin=platform_admin,
        )
        s.add(user)
        await s.flush()
        if tenant is not None:
            s.add(Membership(tenant_id=tenant.id, user_id=user.id, role=role or "admin"))
    return user


async def make_service_key(
    tenant: Tenant, scopes: tuple[str, ...] = ("hierarchy:read",), name: str = "ingest"
) -> tuple[ServicePrincipal, str]:
    """Create a service principal; returns the row and its full key (shown only once)."""
    key, prefix, key_hash = generate_key()
    async with system_session() as s:
        principal = ServicePrincipal(
            tenant_id=tenant.id,
            name=name,
            key_prefix=prefix,
            key_hash=key_hash,
            scopes=sorted(scopes),
        )
        s.add(principal)
    return principal, key


async def make_site(
    tenant: Tenant,
    slug: str = "depot-north",
    name: str | None = None,
    timezone: str = "Asia/Kuala_Lumpur",
) -> Site:
    async with system_session() as s:
        site = Site(
            tenant_id=tenant.id,
            slug=slug,
            name=name if name is not None else slug.replace("-", " ").title(),
            timezone=timezone,
        )
        s.add(site)
    return site


async def make_zone(site: Site, name: str = "Freezer 1", description: str | None = None) -> Zone:
    async with system_session() as s:
        zone = Zone(tenant_id=site.tenant_id, site_id=site.id, name=name, description=description)
        s.add(zone)
    return zone


DEFAULT_CHANNELS: list[dict[str, object]] = [
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "air.humidity", "dataType": "number", "unit": "%"},
    {"key": "door.open", "dataType": "boolean", "unit": None},
]


async def make_device_type(
    tenant: Tenant,
    name: str = "Room sensor",
    channels: list[dict[str, object]] = DEFAULT_CHANNELS,
    decoder: str = "passthrough",
) -> DeviceType:
    async with system_session() as s:
        device_type = DeviceType(
            tenant_id=tenant.id, name=name, decoder=decoder, channels=list(channels)
        )
        s.add(device_type)
    return device_type


async def make_integration(
    tenant: Tenant,
    name: str = "Cloud 1",
    vendor: str = "dummy",
    base_url: str = "https://vendor.example.test",
    credential_ref: str | None = "DUMMY_KEY",
    pull_interval_seconds: int = 300,
    enabled: bool = True,
) -> VendorIntegration:
    return await _insert_integration(
        tenant.id,
        name=name,
        vendor=vendor,
        base_url=base_url,
        credential_ref=credential_ref,
        pull_interval_seconds=pull_interval_seconds,
        enabled=enabled,
    )


async def _insert_integration(
    tenant_id: UUID,
    *,
    name: str,
    vendor: str = "dummy",
    base_url: str = "https://vendor.example.test",
    credential_ref: str | None = "DUMMY_KEY",
    pull_interval_seconds: int = 300,
    enabled: bool = True,
) -> VendorIntegration:
    async with system_session() as s:
        integration = VendorIntegration(
            tenant_id=tenant_id,
            vendor=vendor,
            name=name,
            base_url=base_url,
            credential_ref=credential_ref,
            pull_interval_seconds=pull_interval_seconds,
            enabled=enabled,
        )
        s.add(integration)
    return integration


async def make_gateway(
    site: Site,
    name: str = "Gateway 1",
    kind: str = "physical",
    hardware_id: str | None = None,
    integration: VendorIntegration | None = None,
) -> Gateway:
    """A vendor_cloud gateway without ``integration`` gets a fresh integration of its own."""
    if kind == "vendor_cloud" and integration is None:
        integration = await _insert_integration(site.tenant_id, name=f"Integration for {name}")
    async with system_session() as s:
        gateway = Gateway(
            integration_id=integration.id if integration is not None else None,
            tenant_id=site.tenant_id,
            site_id=site.id,
            kind=kind,
            transport="vendor_api" if kind == "vendor_cloud" else "broker",
            name=name,
            hardware_id=hardware_id,
        )
        s.add(gateway)
    return gateway


_specs: TypeAdapter[list[ChannelSpec]] = TypeAdapter(list[ChannelSpec])


async def make_device(
    zone: Zone,
    device_type: DeviceType,
    external_id: str = "dev-1",
    name: str = "Device 1",
    gateway: Gateway | None = None,
) -> Device:
    """A device with its type's channels; without ``gateway``, its own self_reporting one."""
    async with system_session() as s:
        if gateway is None:
            gateway = Gateway(
                tenant_id=zone.tenant_id,
                site_id=zone.site_id,
                kind="self_reporting",
                transport="broker",
                name=name,
            )
            s.add(gateway)
            await s.flush()
        device = Device(
            tenant_id=zone.tenant_id,
            zone_id=zone.id,
            gateway_id=gateway.id,
            device_type_id=device_type.id,
            external_id=external_id,
            name=name,
        )
        s.add(device)
        await s.flush()
        await create_channels(s, device, _specs.validate_python(device_type.channels))
    return device
