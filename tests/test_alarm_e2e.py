"""Alarms end to end: a reading through a real ingest lane raises, and recovery clears, an
alarm read back through the public API; a silent device raises a silence alarm in the sweep.

The broker lane uses the session EMQX container (``tests/emqx.py``) and the live forwarder.
"""

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import update

from sentrel import simulator
from sentrel.alarms import silence
from sentrel.broker.topics import uplink_topic
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.seed import DEVICE_TYPES
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from sentrel.telemetry.decoders import encode_coldroom_v1
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.emqx import Broker, settle_receptions
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

pytestmark = pytest.mark.e2e

API = "/api/v1"
POLL_TIMEOUT_S = 10
ROOM_RULES = [
    {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"},
    {"key": "temp_low", "condition": "air.temperature < 0", "severity": "minor"},
]


@dataclass
class Setup:
    tenant: Tenant
    device: Device
    admin: dict[str, str]


async def _setup(
    *,
    decoder: str,
    kind: str,
    interval: int | None = None,
    rules: list[dict[str, Any]] | None = None,
) -> Setup:
    tenant = await make_tenant("acme")
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    site = await make_site(tenant)
    zone = await make_zone(site)
    device_type = await make_device_type(
        tenant, channels=DEVICE_TYPES["Room sensor"], decoder=decoder
    )
    async with system_session() as s:
        await s.execute(
            update(DeviceType)
            .where(DeviceType.id == device_type.id)
            .values(
                alarm_rules=ROOM_RULES if rules is None else rules,
                reporting_interval_seconds=interval,
            )
        )
    gateway = await make_gateway(
        site, kind=kind, hardware_id="gw-acme" if kind == "physical" else None
    )
    device = await make_device(zone, device_type, "rs-1", gateway=gateway)
    return Setup(tenant, device, auth_headers(admin, tenant))


def _sim_config(broker: Broker, gateway_id: UUID, kind: str, password: str) -> SimulatorConfig:
    channels = [
        SimChannel(key=str(c["key"]), data_type=c["dataType"])  # type: ignore[arg-type]
        for c in DEVICE_TYPES["Room sensor"]
    ]
    device = SimDevice(external_id="rs-1", decoder="coldroom_v1", channels=channels)
    gateway = SimGateway(
        gateway_id=gateway_id,
        kind=kind,  # type: ignore[arg-type]
        password=password,
        devices=[device],
    )
    return SimulatorConfig(broker_url=broker.url, gateways=[gateway])


async def _credentials(client: httpx.AsyncClient, setup: Setup) -> str:
    response = await client.post(
        f"{API}/gateways/{setup.device.gateway_id}/broker-credentials", headers=setup.admin
    )
    assert response.status_code == 201, response.text
    password = response.json()["password"]
    assert isinstance(password, str)
    return password


async def _alarms(client: httpx.AsyncClient, setup: Setup, **params: str) -> list[dict[str, Any]]:
    params = {"deviceId": str(setup.device.id)} | params
    response = await client.get(f"{API}/alarms", params=params, headers=setup.admin)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _poll_alarm(
    client: httpx.AsyncClient, setup: Setup, rule_key: str, **params: str
) -> dict[str, Any]:
    """The device's alarm for ``rule_key`` once it shows in the list (fails after 10 s)."""
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while True:
        found = [a for a in await _alarms(client, setup, **params) if a["ruleKey"] == rule_key]
        if found:
            return found[0]
        assert time.monotonic() < deadline, f"no {rule_key} alarm"
        await asyncio.sleep(0.2)


async def test_e2e_broker_lane_reading_raises_alarm(
    broker: Broker, client: httpx.AsyncClient
) -> None:
    setup = await _setup(decoder="coldroom_v1", kind="physical")
    gateway_id = setup.device.gateway_id
    password = await _credentials(client, setup)

    # The simulator's excursion drives the device to 12.0 C.
    config = _sim_config(broker, gateway_id, "physical", password)
    await simulator.run(config, once=True, seed=1, excursion="rs-1")
    await settle_receptions()

    alarm = await _poll_alarm(client, setup, "threshold:temp_high")
    assert alarm["status"] == "active"
    assert alarm["kind"] == "threshold"
    assert alarm["severity"] == "major"
    assert alarm["lastValue"]["value"] == 12.0

    async with broker.client(str(gateway_id), password) as mqtt:
        await mqtt.publish(
            uplink_topic(gateway_id, "rs-1"),
            encode_coldroom_v1(temperature=4.0, humidity=60.0, door_open=False),
            qos=1,
        )
    cleared = await _poll_alarm(client, setup, "threshold:temp_high", status="cleared")
    assert cleared["status"] == "cleared"
    assert cleared["clearReason"] == "recovered"
    assert await _alarms(client, setup) == []


async def test_e2e_rest_lane_reading_raises_alarm(client: httpx.AsyncClient) -> None:
    setup = await _setup(decoder="passthrough", kind="self_reporting")
    _, key = await make_service_key(setup.tenant, scopes=("telemetry:write",))
    ingest = {"Authorization": f"Bearer {key}"}

    async def post(temperature: float, minutes_ago: float) -> None:
        ts = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
        body = {"samples": [{"ts": ts, "readings": {"air.temperature": temperature}}]}
        response = await client.post(
            f"{API}/devices/{setup.device.id}/telemetry", json=body, headers=ingest
        )
        assert response.status_code == 200, response.text

    await post(12.0, 2)
    (alarm,) = await _alarms(client, setup)
    assert alarm["ruleKey"] == "threshold:temp_high"
    assert alarm["status"] == "active"
    assert alarm["lastValue"]["value"] == 12.0

    await post(4.0, 1)
    assert await _alarms(client, setup) == []
    (cleared,) = await _alarms(client, setup, status="cleared")
    assert cleared["clearReason"] == "recovered"


async def test_e2e_silence_after_simulator_stops(broker: Broker, client: httpx.AsyncClient) -> None:
    # Self-reporting, so no physical gateway can be the silent one that suppresses the device.
    setup = await _setup(decoder="coldroom_v1", kind="self_reporting", interval=60, rules=[])
    password = await _credentials(client, setup)
    config = _sim_config(broker, setup.device.gateway_id, "self_reporting", password)
    await simulator.run(config, once=True, seed=3)  # one tick, then the simulator stops
    await settle_receptions()

    deadline = time.monotonic() + POLL_TIMEOUT_S
    while True:  # wait for the reading to land
        latest = await client.get(
            f"{API}/devices/{setup.device.id}/telemetry/latest", headers=setup.admin
        )
        if any(r["value"] is not None for r in latest.json()["readings"]):
            break
        assert time.monotonic() < deadline, "no reading arrived"
        await asyncio.sleep(0.2)

    fresh = await silence.sweep_tenant(setup.tenant.id, datetime.now(UTC))
    assert fresh.raised == 0
    assert await _alarms(client, setup, kind="silence") == []

    # The threshold is 3 x 60 s; ten minutes on, the device is silent.
    await silence.sweep_tenant(setup.tenant.id, datetime.now(UTC) + timedelta(minutes=10))
    (alarm,) = await _alarms(client, setup, kind="silence")
    assert alarm["ruleKey"] == "silence"
    assert alarm["status"] == "active"
