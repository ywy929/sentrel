"""Demo data: two cold-chain tenants with sites, zones, users, device types, gateways, devices.

Idempotent by natural key (tenant slug, user email, site slug within a tenant, zone name within
a site, device type name, gateway hardware id, device external id): each row is looked up and
created only when missing, never updated, with one exception: a "Room sensor" type still on the
phase 2 seed decoder (``passthrough``) moves to ``coldroom_v1``, and a seeded type with no
alarm rules yet gains the rules below, and the reporting interval too when it has neither a
reporting interval nor a stale-after of its own (rules already there are never replaced, silence
settings an operator set are never touched). Everything runs in one
system-scope transaction, so a failure leaves nothing half-seeded.

Per site: one physical gateway ``gw-<site-slug>``. Per zone (numbered from 1 in the order listed
below): a room sensor ``<site-slug>-<n>-rs`` through that gateway, and a refrigeration
controller ``<site-slug>-<n>-rc`` that reports for itself (its own self_reporting gateway).

``simulator_config`` rotates the broker credentials of every broker gateway of the demo tenants
and returns them, with each gateway's devices (and each device's zone), in the simulator's
config shape, plus a default scenario schedule on the first tenant's first zone and its room
sensor (the door device), and a physical gateway at another site (the second site's, else any
other of the tenant's that serves neither; with none, the schedule has no gateway silence).

Control: the "Refrigeration controller" type declares ``set_setpoint`` and ``start_defrost``
(only when it declares no commands yet). Sites are write-locked by default; the first site of the
first demo tenant is armed, by one lock event attributed to that tenant's seed admin user, and
only when the site has no lock event yet, so an operator's later lock is never undone. That tenant
also gets the profile "Night setback" and one schedule of it in the armed site's first zone.

Blobs and events: every tenant gets a "Door camera" type (JSON decoder, so it can announce
snapshots). The first site of the first demo tenant has one camera, ``<site-slug>-cam``, in its
first zone, reporting for itself, and a service key ``demo-camera`` holding ``blobs:write`` and
``events:write``. The key is created once and handed back only then (the database keeps just its
hash); a later run finds it and says so. ``simulator_config`` gives the camera ``snapshotEvery``.
The same tenant gets a read-only key ``demo-mcp`` (``mcp:use``, ``hierarchy:read``,
``telemetry:read``, ``alarms:read``) for MCP clients, handled the same way.

Vendor lane: per tenant, one integration per fake vendor cloud (``VENDOR_DEMO``), one
``vendor_cloud`` gateway for each in the tenant's first site, and three devices behind it, one
per zone of that site in turn. Their external ids are the vendor ids ``fakevendor_configs`` lists.
The integration's base URL comes from a template with ``{slug}`` and ``{port}`` (default
``DEFAULT_VENDOR_BASE_URL``, the fakes on this host). The second exception to "never updated": an
integration still on that default moves to another template's URL, so a seeded database follows
the fakes into compose; a URL an operator set is never touched.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel import eastgate as eastgate_module
from sentrel.alarms.rules import AlarmRuleSpec, validate_rules
from sentrel.broker.credentials import issue_secret
from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import ChannelSpec
from sentrel.control.models import ControlProfile, SiteWriteLockEvent, ZoneSchedule
from sentrel.control.spec import Commands
from sentrel.devices.channels import create_channels
from sentrel.devices.models import Device, Gateway
from sentrel.eastgate import VENDOR as EASTGATE_VENDOR
from sentrel.eastgate import VENDOR_DEVICES as EASTGATE_VENDOR_DEVICES
from sentrel.eastgate import VENDOR_GATEWAY_POINT as EASTGATE_VENDOR_POINT
from sentrel.eastgate import seed_eastgate
from sentrel.fakevendors.data import FakeConfig, FakeDevice
from sentrel.hierarchy.models import Site, Zone
from sentrel.identity.models import Membership, ServicePrincipal, User
from sentrel.identity.passwords import hash_password, normalize_email
from sentrel.identity.service_keys import generate_key
from sentrel.tenancy.models import Tenant
from sentrel.vendors.models import VendorIntegration

logger = logging.getLogger("sentrel.seed")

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


# device type name -> channels, in the shape the API takes them
DEVICE_TYPES: dict[str, list[dict[str, object]]] = {
    "Room sensor": [
        {"key": "air.temperature", "dataType": "number", "unit": "°C"},
        {"key": "air.humidity", "dataType": "number", "unit": "%"},
        {"key": "door.open", "dataType": "boolean"},
    ],
    "Refrigeration controller": [
        {"key": "control.setpoint", "dataType": "number", "unit": "°C"},
        {"key": "evaporator.temperature", "dataType": "number", "unit": "°C"},
        {"key": "compressor.running", "dataType": "boolean"},
        {"key": "defrost.active", "dataType": "boolean"},
    ],
    "Door camera": [{"key": "camera.online", "dataType": "boolean"}],
}

# The demo camera (first site of the first tenant), its service key, and how often the simulator
# announces a snapshot (in ticks) for devices of a type.
CAMERA_TYPE = "Door camera"
SERVICE_KEY_NAME = "demo-camera"
SERVICE_KEY_SCOPES = ["blobs:write", "events:write"]
# The demo MCP key (same tenant): read-only, for a client of the MCP server.
MCP_KEY_NAME = "demo-mcp"
MCP_KEY_SCOPES = ["mcp:use", "hierarchy:read", "telemetry:read", "alarms:read"]
SNAPSHOT_EVERY: dict[str, int] = {CAMERA_TYPE: 3}

# The simulator's default scenario schedule: (name, target kind, every, for, offset) in minutes.
# The targets are the first tenant's first zone, its room sensor and a physical gateway at the
# tenant's second site, so the silence never hides the warming room or the open door. All three
# run every hour and overlap from :05 to :20; their alarms are all open from about :06 (temp_high
# about five minutes into the warming, gateway_silence after the three-minute silence threshold
# and a sweep). Twenty minutes of gateway silence outlasts that threshold (3 x 60 s).
SCENARIO_SCHEDULE: tuple[tuple[str, str, int, int, int], ...] = (
    ("room-warming", "zone", 60, 20, 0),
    ("door-left-open", "door", 60, 15, 5),
    ("gateway-silent", "gateway", 60, 20, 0),
)

# device type name -> decoder; types not listed use passthrough
DEVICE_DECODERS: dict[str, str] = {"Room sensor": "coldroom_v1"}
# The decoder every seeded type had before the broker lane; only that one is ever replaced.
_PHASE_2_DECODER = "passthrough"

# device type name -> commands, in the shape the API takes them
DEVICE_COMMANDS: dict[str, list[dict[str, object]]] = {
    "Refrigeration controller": [
        {
            "name": "set_setpoint",
            "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}],
        },
        {"name": "start_defrost"},
    ],
}

PROFILE_NAME = "Night setback"
PROFILE_DEVICE_TYPE = "Refrigeration controller"
PROFILE_STEPS: list[dict[str, object]] = [
    {"at": "06:00", "command": "set_setpoint", "params": {"value": -20}},
    {"at": "22:00", "command": "set_setpoint", "params": {"value": -18}},
]

# device type name -> (alarm rules in the API's shape, reportingIntervalSeconds)
DEVICE_ALARMS: dict[str, tuple[list[dict[str, str]], int]] = {
    "Room sensor": (
        [
            {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"},
            {"key": "temp_low", "condition": "air.temperature < 0", "severity": "minor"},
            {"key": "door_open", "condition": "door.open == true", "severity": "warning"},
        ],
        60,
    ),
    "Refrigeration controller": (
        [
            {
                "key": "evaporator_warm",
                "condition": "evaporator.temperature > -5",
                "severity": "major",
            }
        ],
        60,
    ),
}

# vendor slug -> (credential ref, port of its fake cloud, [(vendor id = device external id, kind)]).
# The kind picks the device type: room -> "Room sensor", fridge -> "Refrigeration controller".
VENDOR_DEMO: dict[str, tuple[str, int, list[tuple[str, str]]]] = {
    "polarbase": (
        "POLARBASE_DEMO",
        9101,
        [("pb-room-1", "room"), ("pb-room-2", "room"), ("pb-fridge-1", "fridge")],
    ),
    "chillnet": (
        "CHILLNET_DEMO",
        9102,
        [("cn-room-1", "room"), ("cn-fridge-1", "fridge"), ("cn-fridge-2", "fridge")],
    ),
}
_VENDOR_TYPES = {"room": "Room sensor", "fridge": "Refrigeration controller"}
DEFAULT_VENDOR_BASE_URL = "http://localhost:{port}"
_VENDOR_PULL_INTERVAL_S = 60


def fakevendor_configs(secrets: dict[str, str], *, eastgate: bool = False) -> dict[str, FakeConfig]:
    """The fake cloud configs for ``VENDOR_DEMO``, by vendor slug, with the given secrets; with
    ``eastgate``, the polarbase cloud also serves Eastgate's vendor devices."""
    extra: dict[str, list[tuple[str, str]]] = (
        {EASTGATE_VENDOR: [(v, k) for v, k, _ in EASTGATE_VENDOR_DEVICES]} if eastgate else {}
    )
    return {
        slug: FakeConfig(
            secret=secrets[slug],
            devices=[FakeDevice(vendor_id=v, kind=k) for v, k in [*devices, *extra.get(slug, [])]],
        )
        for slug, (_, _, devices) in VENDOR_DEMO.items()
    }


_specs: TypeAdapter[list[ChannelSpec]] = TypeAdapter(list[ChannelSpec])
_command_specs: TypeAdapter[Commands] = TypeAdapter(Commands)


@dataclass(frozen=True)
class SignIn:
    email: str
    role: str  # "platform_admin", or the tenant role
    created: bool  # False: the user already existed, and its password is unchanged


@dataclass
class SeedSummary:
    created: dict[str, int] = field(
        default_factory=lambda: (
            {"tenants": 0, "sites": 0, "zones": 0, "users": 0, "memberships": 0}
            | {"device_types": 0, "gateways": 0, "devices": 0, "integrations": 0}
            | {"profiles": 0, "schedules": 0, "lock_events": 0, "service_keys": 0}
        )
    )
    sign_ins: list[SignIn] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    service_key: str | None = None  # the demo key's plaintext, only on the run that created it
    mcp_service_key: str | None = None  # the same for the demo MCP key


async def _get_or_create_user(
    session: AsyncSession,
    summary: SeedSummary,
    email: str,
    password: str,
    display_name: str,
    role: str,
    platform_admin: bool = False,
) -> User:
    email = normalize_email(email)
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
        summary.sign_ins.append(SignIn(email, role, created=True))
    else:
        summary.sign_ins.append(SignIn(email, role, created=False))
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


async def _get_or_create_device_type(
    session: AsyncSession,
    summary: SeedSummary,
    tenant: Tenant,
    name: str,
    channels: list[dict[str, object]],
) -> DeviceType:
    device_type = (
        await session.scalars(
            select(DeviceType).where(
                DeviceType.tenant_id == tenant.id,
                func.lower(DeviceType.name) == name.lower(),
                DeviceType.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    decoder = DEVICE_DECODERS.get(name, "passthrough")
    if device_type is None:
        device_type = DeviceType(tenant_id=tenant.id, name=name, decoder=decoder, channels=channels)
        session.add(device_type)
        await session.flush()
        summary.created["device_types"] += 1
    elif device_type.decoder == _PHASE_2_DECODER and decoder != _PHASE_2_DECODER:
        device_type.decoder = decoder
        await session.flush()
    commands = DEVICE_COMMANDS.get(name)
    if commands is not None and not device_type.commands:
        # Stored the way the API stores them (validated, dumped by alias).
        device_type.commands = [
            c.model_dump(by_alias=True) for c in _command_specs.validate_python(commands)
        ]
        await session.flush()
    alarms = DEVICE_ALARMS.get(name)
    if alarms is not None and not device_type.alarm_rules:
        rules, interval = alarms
        try:
            validate_rules(
                [AlarmRuleSpec.model_validate(r) for r in rules],
                _specs.validate_python(device_type.channels),
            )
        except ValueError as exc:
            # An operator changed the type's channels; their type, their call. Leave it as is.
            summary.notes.append(f"{tenant.slug}: left the alarm rules of '{name}' unset ({exc})")
            return device_type
        device_type.alarm_rules = [dict(r) for r in rules]
        if (
            device_type.reporting_interval_seconds is None
            and device_type.stale_after_seconds is None
        ):
            device_type.reporting_interval_seconds = interval
        await session.flush()
    return device_type


async def _get_or_create_gateway(
    session: AsyncSession, summary: SeedSummary, site: Site, hardware_id: str, name: str
) -> Gateway:
    gateway = (
        await session.scalars(
            select(Gateway).where(
                Gateway.tenant_id == site.tenant_id,
                Gateway.hardware_id == hardware_id,
                Gateway.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if gateway is None:
        gateway = Gateway(
            tenant_id=site.tenant_id,
            site_id=site.id,
            kind="physical",
            transport="broker",
            name=name,
            hardware_id=hardware_id,
        )
        session.add(gateway)
        await session.flush()
        summary.created["gateways"] += 1
    return gateway


async def _get_or_create_vendor_gateway(
    session: AsyncSession,
    summary: SeedSummary,
    site: Site,
    vendor: str,
    base_url_template: str,
    plan: dict[str, float] | None = None,
) -> Gateway:
    """The tenant's integration for ``vendor`` and its ``vendor_cloud`` gateway in ``site``
    (one integration may serve gateways in several sites).

    The demo integration is found by vendor and demo credential ref, not by name, so one an
    operator renamed is still reused rather than duplicated. One still on the default base URL
    moves to the template's."""
    ref, port, _ = VENDOR_DEMO[vendor]
    base_url = base_url_template.format(slug=vendor, port=port)
    name = f"{vendor.capitalize()} demo"
    integration = (
        await session.scalars(
            select(VendorIntegration)
            .where(
                VendorIntegration.tenant_id == site.tenant_id,
                VendorIntegration.vendor == vendor,
                VendorIntegration.credential_ref == ref,
                VendorIntegration.deleted_at.is_(None),
            )
            .order_by(VendorIntegration.created_at, VendorIntegration.id)
        )
    ).first()
    if integration is None:
        integration = VendorIntegration(
            tenant_id=site.tenant_id,
            vendor=vendor,
            name=name,
            base_url=base_url,
            credential_ref=ref,
            pull_interval_seconds=_VENDOR_PULL_INTERVAL_S,
        )
        session.add(integration)
        await session.flush()
        summary.created["integrations"] += 1
    elif integration.base_url != base_url and integration.base_url == (
        DEFAULT_VENDOR_BASE_URL.format(slug=vendor, port=port)
    ):
        integration.base_url = base_url
        await session.flush()
        summary.notes.append(f"integration '{integration.name}' now points at {base_url}")
    gateway = (
        await session.scalars(
            select(Gateway).where(
                Gateway.tenant_id == site.tenant_id,
                Gateway.integration_id == integration.id,
                Gateway.site_id == site.id,
                Gateway.deleted_at.is_(None),
            )
        )
    ).first()
    if gateway is None:
        gateway = Gateway(
            tenant_id=site.tenant_id,
            site_id=site.id,
            kind="vendor_cloud",
            transport="vendor_api",
            name=f"{name} gateway",
            integration_id=integration.id,
            plan=plan,
        )
        session.add(gateway)
        await session.flush()
        summary.created["gateways"] += 1
    return gateway


async def _ensure_device(
    session: AsyncSession,
    summary: SeedSummary,
    zone: Zone,
    device_type: DeviceType,
    external_id: str,
    name: str,
    gateway: Gateway | None,
) -> None:
    """Create the device (with its channels) unless one with this external id is live.

    Without ``gateway`` the device reports for itself, through a self_reporting gateway
    created with it, as the API does.
    """
    exists = (
        await session.scalars(
            select(Device.id).where(
                Device.tenant_id == zone.tenant_id,
                Device.external_id == external_id,
                Device.deleted_at.is_(None),
            )
        )
    ).first()
    if exists is not None:
        return
    if gateway is None:
        gateway = Gateway(
            tenant_id=zone.tenant_id,
            site_id=zone.site_id,
            kind="self_reporting",
            transport="broker",
            name=name,
        )
        session.add(gateway)
        await session.flush()
        summary.created["gateways"] += 1
    device = Device(
        tenant_id=zone.tenant_id,
        zone_id=zone.id,
        gateway_id=gateway.id,
        device_type_id=device_type.id,
        external_id=external_id,
        name=name,
    )
    session.add(device)
    await session.flush()
    await create_channels(session, device, _specs.validate_python(device_type.channels))
    summary.created["devices"] += 1


async def _ensure_service_key(
    session: AsyncSession, summary: SeedSummary, tenant: Tenant, name: str, scopes: list[str]
) -> str | None:
    """The tenant's service key ``name``. Returns its plaintext only when created: nothing
    recoverable is stored."""
    exists = (
        await session.scalars(
            select(ServicePrincipal.id).where(
                ServicePrincipal.tenant_id == tenant.id,
                ServicePrincipal.name == name,
            )
        )
    ).first()
    if exists is not None:
        summary.notes.append(
            f"service key '{name}' of {tenant.slug} already exists "
            "(its value was shown when it was created)"
        )
        return None
    key, prefix, key_hash = generate_key()
    session.add(
        ServicePrincipal(
            tenant_id=tenant.id,
            name=name,
            key_prefix=prefix,
            key_hash=key_hash,
            scopes=scopes,
        )
    )
    await session.flush()
    summary.created["service_keys"] += 1
    return key


async def _arm_site(session: AsyncSession, summary: SeedSummary, site: Site, admin: User) -> None:
    """Unlock the site by one lock event from ``admin``, unless it already has a lock event."""
    has_event = (
        await session.scalars(
            select(SiteWriteLockEvent.id).where(SiteWriteLockEvent.site_id == site.id)
        )
    ).first()
    if has_event is not None:
        return
    before = site.write_locked
    site.write_locked = False
    session.add(
        SiteWriteLockEvent(
            tenant_id=site.tenant_id,
            site_id=site.id,
            locked_before=before,
            locked_after=False,
            changed_by_user_id=admin.id,
        )
    )
    await session.flush()
    summary.created["lock_events"] += 1


async def _ensure_schedule(
    session: AsyncSession,
    summary: SeedSummary,
    tenant: Tenant,
    zone: Zone,
    device_type: DeviceType,
    name: str = PROFILE_NAME,
    steps: Sequence[Mapping[str, object]] = PROFILE_STEPS,
) -> None:
    """The profile (by name) and, unless the zone has a live schedule, one of it."""
    profile = (
        await session.scalars(
            select(ControlProfile).where(
                ControlProfile.tenant_id == tenant.id,
                func.lower(ControlProfile.name) == name.lower(),
                ControlProfile.deleted_at.is_(None),
            )
        )
    ).first()
    if profile is None:
        profile = ControlProfile(
            tenant_id=tenant.id,
            name=name,
            device_type_id=device_type.id,
            steps=[dict(step) for step in steps],
        )
        session.add(profile)
        await session.flush()
        summary.created["profiles"] += 1
    scheduled = (
        await session.scalars(
            select(ZoneSchedule.id).where(
                ZoneSchedule.zone_id == zone.id, ZoneSchedule.deleted_at.is_(None)
            )
        )
    ).first()
    if scheduled is None:
        session.add(ZoneSchedule(tenant_id=tenant.id, zone_id=zone.id, profile_id=profile.id))
        await session.flush()
        summary.created["schedules"] += 1


async def seed_demo(
    session: AsyncSession,
    password: str,
    vendor_base_url: str = DEFAULT_VENDOR_BASE_URL,
    viewer_password: str | None = None,
    *,
    eastgate: bool = False,
) -> SeedSummary:
    """Create whatever demo data is missing, in ``session`` (system scope). Updates only as the
    module docstring says; ``vendor_base_url`` is the integrations' base URL template.

    New users get ``password``, except viewers, who get ``viewer_password`` when it is given."""
    summary = SeedSummary()
    await _get_or_create_user(
        session,
        summary,
        PLATFORM_ADMIN_EMAIL,
        password,
        "Platform Admin",
        "platform_admin",
        platform_admin=True,
    )

    for tenant_number, (slug, (tenant_name, sites)) in enumerate(DEMO.items()):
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
            role_password = viewer_password if role == "viewer" and viewer_password else password
            user = await _get_or_create_user(
                session,
                summary,
                f"{role}@{slug}.example",
                role_password,
                f"{tenant_name} {role}",
                role,
            )
            await _ensure_membership(session, summary, tenant, user, role)
            if role == "admin":
                admin = user

        types = {
            name: await _get_or_create_device_type(session, summary, tenant, name, channels)
            for name, channels in DEVICE_TYPES.items()
        }

        if eastgate and tenant_number == 0:
            eastgate_site, eastgate_zones = await seed_eastgate(
                session, summary, tenant, DEVICE_TYPES
            )
            # Armed, like the first demo site: its freezers' defrost schedule must send.
            if admin is not None:
                await _arm_site(session, summary, eastgate_site, admin)
            eastgate_gateway = await _get_or_create_vendor_gateway(
                session,
                summary,
                eastgate_site,
                EASTGATE_VENDOR,
                vendor_base_url,
                plan=dict(EASTGATE_VENDOR_POINT),
            )
            for zone_code, freezer in eastgate_zones.items():
                if zone_code.startswith("f"):  # the freezers defrost twice a day
                    await _ensure_schedule(
                        session,
                        summary,
                        tenant,
                        freezer,
                        types["Refrigeration controller"],
                        eastgate_module.DEFROST_PROFILE,
                        eastgate_module.DEFROST_STEPS,
                    )
            for vendor_id, kind, zone_code in EASTGATE_VENDOR_DEVICES:
                await _ensure_device(
                    session,
                    summary,
                    eastgate_zones[zone_code],
                    types[_VENDOR_TYPES[kind]],
                    vendor_id,
                    f"{EASTGATE_VENDOR.capitalize()} {vendor_id}",
                    eastgate_gateway,
                )

        for site_number, (site_slug, site_name, timezone, zone_names) in enumerate(sites):
            site_zones: list[Zone] = []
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
            gateway = await _get_or_create_gateway(
                session, summary, site, f"gw-{site_slug}", f"{site_name} gateway"
            )
            for number, zone_name in enumerate(zone_names, start=1):
                zone = (
                    await session.scalars(
                        select(Zone).where(
                            Zone.site_id == site.id,
                            func.lower(Zone.name) == zone_name.lower(),
                            Zone.deleted_at.is_(None),
                        )
                    )
                ).first()
                if zone is None:
                    zone = Zone(tenant_id=tenant.id, site_id=site.id, name=zone_name)
                    session.add(zone)
                    await session.flush()
                    summary.created["zones"] += 1
                site_zones.append(zone)
                await _ensure_device(
                    session,
                    summary,
                    zone,
                    types["Room sensor"],
                    f"{site_slug}-{number}-rs",
                    f"{zone_name} room sensor",
                    gateway,
                )
                await _ensure_device(
                    session,
                    summary,
                    zone,
                    types["Refrigeration controller"],
                    f"{site_slug}-{number}-rc",
                    f"{zone_name} controller",
                    None,
                )
            if tenant_number == 0 and site_number == 0:
                await _arm_site(session, summary, site, admin)
                await _ensure_device(
                    session,
                    summary,
                    site_zones[0],
                    types[CAMERA_TYPE],
                    f"{site_slug}-cam",
                    f"{site_name} door camera",
                    None,
                )
                summary.service_key = await _ensure_service_key(
                    session, summary, tenant, SERVICE_KEY_NAME, SERVICE_KEY_SCOPES
                )
                summary.mcp_service_key = await _ensure_service_key(
                    session, summary, tenant, MCP_KEY_NAME, MCP_KEY_SCOPES
                )
                await _ensure_schedule(
                    session, summary, tenant, site_zones[0], types[PROFILE_DEVICE_TYPE]
                )
            if site_number == 0:
                for vendor, (_, _, vendor_devices) in VENDOR_DEMO.items():
                    vendor_gateway = await _get_or_create_vendor_gateway(
                        session, summary, site, vendor, vendor_base_url
                    )
                    for i, (vendor_id, kind) in enumerate(vendor_devices):
                        zone = site_zones[i % len(site_zones)]  # however many zones the site has
                        await _ensure_device(
                            session,
                            summary,
                            zone,
                            types[_VENDOR_TYPES[kind]],
                            vendor_id,
                            f"{vendor.capitalize()} {vendor_id}",
                            vendor_gateway,
                        )
    await session.flush()
    return summary


def _quiet_gateway(
    gateways: Sequence[Gateway],
    rows: Sequence[Any],
    zone_id: object,
    door_gateway_id: object,
    first_sites: list[tuple[str, str, str, list[str]]],
) -> object | None:
    """The gateway-silent target: the first tenant's second site's physical gateway, else
    another physical gateway of that tenant serving neither the warming zone nor the door."""
    door_gateway = next(g for g in gateways if g.id == door_gateway_id)
    serving = {row.gateway_id for row in rows if row.zone_id == zone_id} | {door_gateway_id}
    candidates = [
        g
        for g in gateways
        if g.kind == "physical" and g.tenant_id == door_gateway.tenant_id and g.id not in serving
    ]
    second = f"gw-{first_sites[1][0]}" if len(first_sites) > 1 else None
    preferred = [g for g in candidates if g.hardware_id == second]
    chosen = preferred or candidates
    return chosen[0].id if chosen else None


async def simulator_config(session: AsyncSession, broker_url: str) -> dict[str, object]:
    """Issue a new broker secret to every live broker gateway of the demo tenants (the old one
    stops working) and return the simulator config: ``{brokerUrl, gateways: [...]}``.

    Run in ``session`` (system scope), after ``seed_demo``. The result holds the passwords.
    """
    tenant_ids = (
        await session.scalars(
            select(Tenant.id).where(Tenant.slug.in_(DEMO), Tenant.deleted_at.is_(None))
        )
    ).all()
    gateways = (
        await session.scalars(
            select(Gateway)
            .where(
                Gateway.tenant_id.in_(tenant_ids),
                Gateway.transport == "broker",
                Gateway.deleted_at.is_(None),
            )
            .order_by(Gateway.kind, Gateway.name, Gateway.id)
            .with_for_update(key_share=True)
        )
    ).all()
    rows = (
        await session.execute(
            select(
                Device.gateway_id,
                Device.id,
                Device.zone_id,
                Device.external_id,
                DeviceType.decoder,
                DeviceType.channels,
                DeviceType.name,
                Zone.site_id,
            )
            .join(DeviceType, DeviceType.id == Device.device_type_id)
            .join(Zone, Zone.id == Device.zone_id)
            .where(Device.gateway_id.in_([g.id for g in gateways]), Device.deleted_at.is_(None))
            .order_by(Device.external_id)
        )
    ).all()
    devices: dict[object, list[dict[str, object]]] = {}
    door_device: tuple[object, object] | None = None  # (zone id, gateway id)
    _, first_sites = next(iter(DEMO.values()))
    door_external_id = f"{first_sites[0][0]}-1-rs"
    for gateway_id, device_id, zone_id, external_id, decoder, channels, type_name, site_id in rows:
        if external_id == door_external_id:
            door_device = (zone_id, gateway_id)
        entry: dict[str, object] = {
            "deviceId": str(device_id),
            "zoneId": str(zone_id),
            "externalId": external_id,
            "decoder": decoder,
            "channels": [{"key": c["key"], "dataType": c["dataType"]} for c in channels],
            "siteId": str(site_id),
        }
        if type_name in SNAPSHOT_EVERY:
            entry["snapshotEvery"] = SNAPSHOT_EVERY[type_name]
        devices.setdefault(gateway_id, []).append(entry)
    eastgate_module.simulate([entry for entries in devices.values() for entry in entries])
    issued_at = datetime.now(UTC)
    out: list[dict[str, object]] = []
    for gateway in gateways:
        secret, secret_hash = issue_secret()
        gateway.broker_secret_hash = secret_hash
        gateway.broker_secret_issued_at = issued_at
        out.append(
            {
                "gatewayId": str(gateway.id),
                "kind": gateway.kind,
                "password": secret,
                "devices": devices.get(gateway.id, []),
            }
        )
    await session.flush()
    schedule: list[dict[str, object]] = []
    if door_device is not None:  # unless an operator removed it
        zone_id, door_gateway_id = door_device
        targets = {"zone": str(zone_id), "door": door_external_id}
        quiet = _quiet_gateway(gateways, rows, zone_id, door_gateway_id, first_sites)
        if quiet is not None:
            targets["gateway"] = str(quiet)
        else:
            logger.warning(
                "no physical gateway away from the warming zone; the default schedule leaves "
                "gateway-silent out"
            )
        for name, kind, every, duration, offset in SCENARIO_SCHEDULE:
            if kind not in targets:
                continue
            schedule.append(
                {
                    "name": name,
                    "target": targets[kind],
                    "everyMinutes": every,
                    "durationMinutes": duration,
                    "offsetMinutes": offset,
                }
            )
    schedule.extend(await _eastgate_incidents(session, tenant_ids, gateways))
    return {"brokerUrl": broker_url, "gateways": out, "scenarios": schedule}


async def _eastgate_incidents(
    session: AsyncSession, tenant_ids: Sequence[object], gateways: Sequence[Gateway]
) -> list[dict[str, object]]:
    """Eastgate's incident schedule, when Eastgate was seeded."""
    site = (
        await session.scalars(
            select(Site).where(
                Site.tenant_id.in_(tenant_ids),
                Site.slug == eastgate_module.SLUG,
                Site.deleted_at.is_(None),
            )
        )
    ).first()
    if site is None:
        return []
    zones = {
        z.name: z.id
        for z in await session.scalars(
            select(Zone).where(Zone.site_id == site.id, Zone.deleted_at.is_(None))
        )
    }
    by_hardware = {g.hardware_id: g.id for g in gateways if g.hardware_id is not None}
    return eastgate_module.incidents(site.id, zones, by_hardware)
