"""MQTT over WebSockets: what a device outside the host does through the tunnel. The simulator
connects to EMQX's WebSocket listener (``ws://<host>:<8083 mapped>/mqtt``), and its uplink goes
through the live forwarder to the API like any other (``tests/emqx.py``)."""

import asyncio
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from sentrel import simulator
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from tests.conftest import auth_headers
from tests.emqx import Broker, settle_receptions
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

POLL_TIMEOUT_S = 10


async def test_e2e_simulator_uplink_over_websockets_is_stored(
    broker: Broker, client: httpx.AsyncClient
) -> None:
    assert broker.ws_url.startswith("ws://") and broker.ws_url.endswith("/mqtt")
    tenant = await make_tenant("acme")
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    headers = auth_headers(admin, tenant)
    site = await make_site(tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(tenant, decoder="coldroom_v1")
    device = await make_device(zone, device_type, "ws-1", gateway=gateway)
    issued = await client.post(f"/api/v1/gateways/{gateway.id}/broker-credentials", headers=headers)
    assert issued.status_code == 201, issued.text
    config = SimulatorConfig(
        broker_url=broker.ws_url,
        gateways=[
            SimGateway(
                gateway_id=gateway.id,
                kind="physical",
                password=issued.json()["password"],
                devices=[
                    SimDevice(
                        external_id=device.external_id,
                        decoder=device_type.decoder,
                        channels=[
                            SimChannel(key=str(c["key"]), data_type=c["dataType"])  # type: ignore[arg-type]
                            for c in device_type.channels
                        ],
                    )
                ],
            )
        ],
    )

    await simulator.run(config, once=True, seed=3, retry=False)
    await settle_receptions()

    deadline = time.monotonic() + POLL_TIMEOUT_S
    items: list[dict[str, Any]] = []
    while not items:
        response = await client.get(f"/api/v1/gateways/{gateway.id}/receptions", headers=headers)
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        if not items:
            assert time.monotonic() < deadline, "no reception logged"
            await asyncio.sleep(0.2)
    (reception,) = items
    assert reception["outcome"] == "stored"
    assert reception["externalId"] == "ws-1"
    assert reception["accepted"] == 3
    latest = await client.get(f"/api/v1/devices/{device.id}/telemetry/latest", headers=headers)
    assert latest.status_code == 200, latest.text
    assert {r["key"] for r in latest.json()["readings"]} == {
        "air.temperature",
        "air.humidity",
        "door.open",
    }


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("curl") is None, reason="no curl")
def test_e2e_verify_script_handshake_is_accepted_by_the_real_listener(broker: Broker) -> None:
    # The post-deploy checker's MQTT check must see a real EMQX answer its upgrade with a 101.
    script = Path(__file__).resolve().parent.parent / "scripts" / "verify_public.sh"
    base = broker.ws_url.removeprefix("ws://").removesuffix("/mqtt")
    out = subprocess.run(
        ["bash", str(script), f"http://{base}", f"http://{base}"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert "ok    mqtt host /mqtt accepts the WebSocket upgrade" in out.stdout, out.stdout
