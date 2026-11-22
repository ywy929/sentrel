"""Scenario mode end to end: the simulator runs in-process against the session EMQX container
with its control endpoint up; a warming room raises ``temp_high`` on ingest for the device in
that zone only, and a door left open, started through ``sentrel scenario start``, raises
``door_open``.
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from typer.testing import CliRunner as TyperRunner

from sentrel import simulator
from sentrel.catalogue.models import DeviceType
from sentrel.cli import app as cli_app
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.scenarios import ControlEndpoint, ScenarioBook, bind_control
from sentrel.seed import DEVICE_TYPES
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from tests.conftest import auth_headers
from tests.emqx import Broker, stop_simulator
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

pytestmark = pytest.mark.e2e

API = "/api/v1"
POLL_TIMEOUT_S = 20
RULES = [
    {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"},
    {"key": "door_open", "condition": "door.open == true", "severity": "warning"},
]


async def _alarms(
    client: httpx.AsyncClient, device: Device, headers: dict[str, str]
) -> list[dict[str, Any]]:
    response = await client.get(
        f"{API}/alarms", params={"deviceId": str(device.id)}, headers=headers
    )
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _poll(
    client: httpx.AsyncClient, device: Device, headers: dict[str, str], rule_key: str
) -> dict[str, Any]:
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while True:
        found = [a for a in await _alarms(client, device, headers) if a["ruleKey"] == rule_key]
        if found:
            return found[0]
        assert time.monotonic() < deadline, f"no {rule_key} alarm on {device.external_id}"
        await asyncio.sleep(0.2)


async def test_e2e_room_warming_raises_temp_high_in_that_zone(
    broker: Broker, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Doors never flip on their own, so only the scenario can open one.
    monkeypatch.setattr(simulator, "FLIP_PROBABILITY", 0.0)
    tenant = await make_tenant("acme")
    admin = auth_headers(await make_user("admin@acme.example", tenant=tenant, role="admin"), tenant)
    site = await make_site(tenant)
    warm_zone = await make_zone(site, "Chiller A")
    calm_zone = await make_zone(site, "Chiller B")
    room_type = await make_device_type(
        tenant, channels=DEVICE_TYPES["Room sensor"], decoder="coldroom_v1"
    )
    async with system_session() as s:
        await s.execute(
            update(DeviceType).where(DeviceType.id == room_type.id).values(alarm_rules=RULES)
        )
    gateway = await make_gateway(site, kind="physical", hardware_id="gw-acme")
    warm = await make_device(warm_zone, room_type, "rs-1", gateway=gateway)
    calm = await make_device(calm_zone, room_type, "rs-2", gateway=gateway)
    minted = await client.post(f"{API}/gateways/{gateway.id}/broker-credentials", headers=admin)
    assert minted.status_code == 201, minted.text

    channels = [
        SimChannel(key=str(c["key"]), data_type=c["dataType"])  # type: ignore[arg-type]
        for c in DEVICE_TYPES["Room sensor"]
    ]
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=gateway.id,
                kind="physical",
                password=minted.json()["password"],
                devices=[
                    SimDevice(
                        external_id=d.external_id,
                        decoder="coldroom_v1",
                        channels=channels,
                        zone_id=d.zone_id,
                    )
                    for d in (warm, calm)
                ],
            )
        ],
    )
    book = ScenarioBook(config)
    # Started ten minutes ago, so the room is already at its +8 C cap: the ramp itself is
    # covered in test_scenarios.py, and real minutes are too slow for a test.
    book.start("room-warming", str(warm_zone.id), 30, datetime.now(UTC) - timedelta(minutes=10))
    sock = bind_control("127.0.0.1", 0)
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    running = asyncio.create_task(
        simulator.run(
            config, interval_s=0.5, seed=4, book=book, control=ControlEndpoint(sock, None)
        )
    )
    try:
        alarm = await _poll(client, warm, admin, "threshold:temp_high")
        assert alarm["status"] == "active"
        assert alarm["lastValue"]["value"] > 8
        # The same ticks reached the other room: no door alarm before the scenario starts.
        assert all(
            a["ruleKey"] != "threshold:door_open" for a in await _alarms(client, calm, admin)
        )

        # On demand, through the CLI and the simulator's control endpoint.
        started = await asyncio.to_thread(
            TyperRunner().invoke,
            cli_app,
            ["scenario", "start", "door-left-open", "--target", "rs-2", "--minutes", "5"]
            + ["--url", url],
        )
        assert started.exit_code == 0, started.output
        listed = await asyncio.to_thread(
            TyperRunner().invoke, cli_app, ["scenario", "list", "--url", url]
        )
        assert "room-warming" in listed.output and "door-left-open" in listed.output
        door = await _poll(client, calm, admin, "threshold:door_open")
        assert door["status"] == "active"

        # The calm zone never warmed.
        assert all(
            a["ruleKey"] != "threshold:temp_high" for a in await _alarms(client, calm, admin)
        )
    finally:
        await stop_simulator(running)
