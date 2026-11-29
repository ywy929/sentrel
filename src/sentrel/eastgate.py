"""Eastgate Distribution Centre: an opt-in demo site at the scale an operations console needs.

``sentrel seed --eastgate`` adds it to the first demo tenant: a warehouse with a 120 x 80 m
plan, twelve zones laid out as rooms (four freezers, five chillers, three docks), three
physical gateways (one per row of rooms) and 270 devices behind them; the seed adds a fourth,
a vendor cloud gateway on the polarbase demo integration, with three more devices. Freezers
and chillers have a controller, probes, two door sensors and a compressor meter; freezers also
have a zone meter that sums the room; docks have probes and doors; six zones have a camera. A
few probes have no plan point and a few are out of service, as a real fleet does. It also
declares, on the tenant's device types, how a console should show them (labels, lead
readings, the running marker, energy and power).

Like the rest of the seed it is idempotent: what exists is found, never updated, except that a
type which declares nothing gets the declarations below.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.rules import AlarmRuleSpec, validate_rules
from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import ChannelSpec
from sentrel.devices.channels import create_channels
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Site, Zone
from sentrel.scenarios import DOOR_KEY
from sentrel.tenancy.models import Tenant

SLUG = "eastgate"
NAME = "Eastgate Distribution Centre"
TIMEZONE = "Europe/London"
PLAN = {"width": 120.0, "height": 80.0}

# Alarm rules for Eastgate's new types, set when a type has none (an operator's rules stay).
NEW_TYPE_ALARMS: dict[str, list[dict[str, str]]] = {
    "Door sensor": [{"key": "door_open", "condition": "door.open == true", "severity": "warning"}],
}

NEW_TYPES: dict[str, list[dict[str, object]]] = {
    "Door sensor": [{"key": "door.open", "dataType": "boolean"}],
    "Compressor meter": [
        {"key": "power", "dataType": "number", "unit": "W"},
        {"key": "energy.total", "dataType": "number", "unit": "kWh"},
        {"key": "compressor.running", "dataType": "boolean"},
    ],
    "Zone meter": [
        {"key": "power", "dataType": "number", "unit": "W"},
        {"key": "energy.total", "dataType": "number", "unit": "kWh"},
    ],
}

# type name -> (kind, service, lead, {channel key: declarations})
DECLARATIONS: dict[str, tuple[str, str, list[str], dict[str, dict[str, Any]]]] = {
    "Room sensor": (
        "Room probe",
        "Refrigeration",
        ["air.temperature", "air.humidity", "door.open"],
        {
            "air.temperature": {"label": "Air", "kind": "measurement"},
            "air.humidity": {"label": "Humidity", "kind": "measurement"},
            "door.open": {"label": "Door", "kind": "state", "stateWords": ["shut", "open"]},
        },
    ),
    "Refrigeration controller": (
        "Controller",
        "Refrigeration",
        ["control.setpoint", "evaporator.temperature", "compressor.running"],
        {
            "control.setpoint": {"label": "Setpoint", "kind": "measurement"},
            "evaporator.temperature": {"label": "Evaporator", "kind": "measurement"},
            "compressor.running": {
                "label": "Compressor",
                "kind": "state",
                "stateWords": ["stopped", "running"],
                "isRunning": True,
            },
            "defrost.active": {
                "label": "Defrost",
                "kind": "state",
                "stateWords": ["off", "defrosting"],
            },
        },
    ),
    "Door camera": (
        "Camera",
        "Doors",
        ["camera.online"],
        {
            "camera.online": {
                "label": "Camera",
                "kind": "state",
                "stateWords": ["offline", "online"],
            }
        },
    ),
    "Door sensor": (
        "Door sensor",
        "Doors",
        ["door.open"],
        {"door.open": {"label": "Door", "kind": "state", "stateWords": ["shut", "open"]}},
    ),
    "Compressor meter": (
        "Energy meter",
        "Energy",
        ["power", "energy.total"],
        {
            "power": {
                "label": "Power",
                "kind": "measurement",
                "quantity": "power",
                "additive": True,
            },
            "energy.total": {
                "label": "Energy",
                "kind": "measurement",
                "quantity": "energy",
                "runningTotal": True,
                "additive": True,
            },
            "compressor.running": {
                "label": "Compressor",
                "kind": "state",
                "stateWords": ["stopped", "running"],
                "isRunning": True,
            },
        },
    ),
    "Zone meter": (
        "Zone meter",
        "Energy",
        ["power", "energy.total"],
        {
            "power": {
                "label": "Room power",
                "kind": "measurement",
                "quantity": "power",
                "additive": True,
            },
            "energy.total": {
                "label": "Room energy",
                "kind": "measurement",
                "quantity": "energy",
                "runningTotal": True,
                "additive": True,
            },
        },
    ),
}


@dataclass(frozen=True)
class ZoneSpec:
    code: str  # f1, c3, d2
    name: str
    probes: int
    controller: bool
    meter: bool
    zone_meter: bool
    camera: bool


def _zones() -> list[ZoneSpec]:
    out: list[ZoneSpec] = []
    for n in range(1, 5):
        out.append(ZoneSpec(f"f{n}", f"Freezer {n}", 22, True, True, True, n <= 2))
    for n in range(1, 6):
        out.append(ZoneSpec(f"c{n}", f"Chiller {n}", 20, True, True, False, n <= 2))
    for n in range(1, 4):
        out.append(ZoneSpec(f"d{n}", f"Dock {n}", 10, False, False, False, n <= 2))
    return out


ZONES = _zones()
GATEWAY_LETTERS = "abc"
# One gateway per row of four rooms, on the corridor below it.
GATEWAY_POINTS = [(60.0, 27.0), (60.0, 53.0), (60.0, 79.0)]
# The vendor cloud's devices, by vendor id: (kind, zone code). Its gateway sits by the office.
VENDOR = "polarbase"
VENDOR_DEVICES = [
    ("pb-eastgate-1", "fridge", "f1"),
    ("pb-eastgate-2", "room", "c1"),
    ("pb-eastgate-3", "room", "d1"),
]
VENDOR_GATEWAY_POINT = {"x": 118.0, "y": 79.0}
# Probes taken out of service by "operators", by (zone code, probe number).
OUT_OF_SERVICE = {("c3", 19), ("c3", 20), ("d3", 10), ("f4", 22)}

_specs: TypeAdapter[list[ChannelSpec]] = TypeAdapter(list[ChannelSpec])


class Summary(Protocol):
    created: dict[str, int]


def zone_rect(index: int) -> dict[str, float]:
    """Rooms in a 4 x 3 grid, 28 x 24 m each, with 2 m corridors between them."""
    col, row = index % 4, index // 4
    return {"x": 2.0 + col * 30.0, "y": 2.0 + row * 26.0, "width": 28.0, "height": 24.0}


def probe_point(rect: dict[str, float], n: int) -> dict[str, float] | None:
    """Probes in rows of six inside the room; every tenth one was never placed on the plan."""
    if n % 10 == 0:
        return None
    k = n - 1
    return {"x": rect["x"] + 2.0 + (k % 6) * 4.5, "y": rect["y"] + 3.0 + (k // 6) * 4.5}


def declared(
    name: str, channels: list[dict[str, Any]]
) -> tuple[str, str, list[str], list[dict[str, Any]]]:
    kind, service, lead, by_key = DECLARATIONS[name]
    merged = [{**c, **by_key.get(str(c["key"]), {})} for c in channels]
    # Stored the way the API stores them: validated, dumped by alias, unset declarations left out.
    return (
        kind,
        service,
        lead,
        [c.model_dump(by_alias=True) for c in _specs.validate_python(merged)],
    )


async def _type(
    session: AsyncSession,
    summary: Summary,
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
    if device_type is None:
        device_type = DeviceType(
            tenant_id=tenant.id, name=name, decoder="passthrough", channels=channels
        )
        session.add(device_type)
        await session.flush()
        summary.created["device_types"] += 1
    if device_type.kind is None and not device_type.lead and name in DECLARATIONS:
        try:
            kind, service, lead, merged = declared(name, list(device_type.channels))
        except ValueError:
            return device_type  # an operator changed the channels; their type, their call
        if all(k in {c["key"] for c in merged} for k in lead):
            device_type.kind, device_type.service, device_type.lead = kind, service, lead
            device_type.channels = merged
            await session.flush()
    rules = NEW_TYPE_ALARMS.get(name)
    if rules is not None and not device_type.alarm_rules:
        try:
            validate_rules(
                [AlarmRuleSpec.model_validate(r) for r in rules],
                [ChannelSpec.model_validate(c) for c in device_type.channels],
            )
        except ValueError:
            return device_type  # an operator changed the channels; their type, their call
        device_type.alarm_rules = [dict(r) for r in rules]
        await session.flush()
    return device_type


async def _device(
    session: AsyncSession,
    summary: Summary,
    zone: Zone,
    device_type: DeviceType,
    external_id: str,
    name: str,
    gateway: Gateway | None,
    plan: dict[str, float] | None,
    in_service: bool = True,
) -> None:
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
        plan=plan,
        in_service=in_service,
    )
    session.add(device)
    await session.flush()
    await create_channels(session, device, _specs.validate_python(device_type.channels))
    summary.created["devices"] += 1


async def seed_eastgate(
    session: AsyncSession,
    summary: Summary,
    tenant: Tenant,
    base_types: dict[str, list[dict[str, object]]],
) -> tuple[Site, dict[str, Zone]]:
    """Add Eastgate to ``tenant`` (the first demo tenant), with the console's declarations.

    Returns the site and its zones by code, for the vendor lane the seed adds beside it."""
    types = {
        name: await _type(session, summary, tenant, name, channels)
        for name, channels in {**base_types, **NEW_TYPES}.items()
    }
    site = (
        await session.scalars(
            select(Site).where(
                Site.tenant_id == tenant.id, Site.slug == SLUG, Site.deleted_at.is_(None)
            )
        )
    ).one_or_none()
    if site is None:
        site = Site(tenant_id=tenant.id, slug=SLUG, name=NAME, timezone=TIMEZONE, plan=dict(PLAN))
        session.add(site)
        await session.flush()
        summary.created["sites"] += 1
    gateways: list[Gateway] = []
    for letter, (x, y) in zip(GATEWAY_LETTERS, GATEWAY_POINTS, strict=True):
        hardware_id = f"gw-{SLUG}-{letter}"
        gateway = (
            await session.scalars(
                select(Gateway).where(
                    Gateway.tenant_id == tenant.id,
                    Gateway.hardware_id == hardware_id,
                    Gateway.deleted_at.is_(None),
                )
            )
        ).first()
        if gateway is None:
            gateway = Gateway(
                tenant_id=tenant.id,
                site_id=site.id,
                kind="physical",
                transport="broker",
                name=f"Eastgate gateway {letter.upper()}",
                hardware_id=hardware_id,
                plan={"x": x, "y": y},
            )
            session.add(gateway)
            await session.flush()
            summary.created["gateways"] += 1
        gateways.append(gateway)

    by_code: dict[str, Zone] = {}
    for index, spec in enumerate(ZONES):
        rect = zone_rect(index)
        zone = (
            await session.scalars(
                select(Zone).where(
                    Zone.site_id == site.id,
                    func.lower(Zone.name) == spec.name.lower(),
                    Zone.deleted_at.is_(None),
                )
            )
        ).first()
        if zone is None:
            zone = Zone(tenant_id=tenant.id, site_id=site.id, name=spec.name, plan=dict(rect))
            session.add(zone)
            await session.flush()
            summary.created["zones"] += 1
        by_code[spec.code] = zone
        gateway = gateways[index // 4]
        prefix = f"{SLUG}-{spec.code}"
        x, y = rect["x"], rect["y"]
        if spec.controller:
            await _device(
                session,
                summary,
                zone,
                types["Refrigeration controller"],
                f"{prefix}-rc",
                f"{spec.name} controller",
                None,
                {"x": x + 26.0, "y": y + 2.0},
            )
        for n in range(1, spec.probes + 1):
            await _device(
                session,
                summary,
                zone,
                types["Room sensor"],
                f"{prefix}-rs-{n:02d}",
                f"{spec.name} probe {n}",
                gateway,
                probe_point(rect, n),
                in_service=(spec.code, n) not in OUT_OF_SERVICE,
            )
        for n, dx in ((1, 7.0), (2, 21.0)):
            await _device(
                session,
                summary,
                zone,
                types["Door sensor"],
                f"{prefix}-door-{n}",
                f"{spec.name} door {n}",
                gateway,
                {"x": x + dx, "y": y + 24.0},
            )
        if spec.meter:
            await _device(
                session,
                summary,
                zone,
                types["Compressor meter"],
                f"{prefix}-meter",
                f"{spec.name} compressor meter",
                gateway,
                {"x": x + 26.0, "y": y + 4.0},
            )
        if spec.zone_meter:
            await _device(
                session,
                summary,
                zone,
                types["Zone meter"],
                f"{prefix}-zmeter",
                f"{spec.name} zone meter",
                gateway,
                {"x": x + 24.0, "y": y + 4.0},
            )
        if spec.camera:
            await _device(
                session,
                summary,
                zone,
                types["Door camera"],
                f"{prefix}-cam",
                f"{spec.name} door camera",
                None,
                {"x": x + 14.0, "y": y + 23.5},
            )
    return site, by_code


# ---- the defrost schedule -------------------------------------------------------------------
# Each freezer's controller defrosts at 06:00 and 18:00 local time; a defrost lasts 30 minutes
# in the simulator and in the console, so expected and measured can be compared.
DEFROST_PROFILE = "Eastgate freezer defrost"
DEFROST_STEPS: list[dict[str, object]] = [
    {"at": "05:30", "command": "set_setpoint", "params": {"value": -20}},
    {"at": "06:00", "command": "start_defrost", "params": {}},
    {"at": "18:00", "command": "start_defrost", "params": {}},
]


# ---- the simulator -------------------------------------------------------------------------
# Probes report every 30 s (the live chart's fast kind), everything else every minute, cameras
# never: Eastgate stays inside what the forwarder's one-at-a-time pushes can take.
PROBE_SECONDS = 30
OTHER_SECONDS = 60
NONSENSE_PROBE = f"{SLUG}-f1-rs-07"  # reads -200 C until an operator flags it
SILENT_PROBE = f"{SLUG}-c2-rs-05"
OFF_SCHEDULE_CONTROLLER = f"{SLUG}-f2-rc"
WARMING_ZONE = "Freezer 3"
SILENT_GATEWAY = f"gw-{SLUG}-c"
FLOOD_DOORS = 12
# (name, target kind, every, duration, offset) minutes; the incidents of §15.5.
INCIDENTS: tuple[tuple[str, str, int, int, int], ...] = (
    ("probe-silent", "probe", 240, 240, 0),
    ("gateway-silent", "gateway", 60, 20, 40),
    ("room-warming", "zone", 180, 45, 20),
    # Daily at 10:00 and 22:00 UTC: outside the 06:00 and 18:00 local windows in GMT and BST.
    ("defrost-off-schedule", "controller", 1440, 20, 600),
    ("defrost-off-schedule", "controller", 1440, 20, 1320),
    ("door-flood", "site", 90, 10, 5),
)


def simulate(entries: list[dict[str, object]]) -> None:
    """Add Eastgate's cadence, quiet cameras, shut doors, the nonsense probe and the flood order
    to its devices' simulator entries (each with ``externalId``); other devices are left
    alone."""
    doors: list[dict[str, object]] = []
    for entry in entries:
        external_id = str(entry["externalId"])
        if not external_id.startswith(f"{SLUG}-"):
            continue
        if external_id.endswith("-cam"):
            entry["quiet"] = True
            continue
        entry["everySeconds"] = PROBE_SECONDS if "-rs-" in external_id else OTHER_SECONDS
        # Doors stay shut unless an incident (a door left open, a flood) opens them: a door
        # flipping at random on every probe raised about 260 alarms an hour, so the flood rule
        # fired all day and the incidents could not be told from the noise.
        fixed: dict[str, object] = {DOOR_KEY: False}
        if external_id == NONSENSE_PROBE:
            fixed["air.temperature"] = -200.0
        entry["fixed"] = fixed
        if "-door-" in external_id:
            doors.append(entry)
    for order, entry in enumerate(sorted(doors, key=lambda e: str(e["externalId"]))[:FLOOD_DOORS]):
        entry["floodOrder"] = order


def incidents(
    site_id: object, zone_ids: Mapping[str, object], gateway_ids: Mapping[str, object]
) -> list[dict[str, object]]:
    """Eastgate's incident schedule for the simulator, given its site, zones by name and
    gateways by hardware id; an incident whose target an operator removed is left out."""
    targets: dict[str, object | None] = {
        "probe": SILENT_PROBE,
        "gateway": gateway_ids.get(SILENT_GATEWAY),
        "zone": zone_ids.get(WARMING_ZONE),
        "controller": OFF_SCHEDULE_CONTROLLER,
        "site": site_id,
    }
    return [
        {
            "name": name,
            "target": str(targets[kind]),
            "everyMinutes": every,
            "durationMinutes": duration,
            "offsetMinutes": offset,
        }
        for name, kind, every, duration, offset in INCIDENTS
        if targets[kind] is not None
    ]
