"""Control end to end, on both transports.

The acceptance: a command reaches a simulated device on both transports, and is refused when
the site is write-locked. The vendor test runs the fake chillnet on a real port (no broker,
so no ``e2e`` marker); the broker test starts EMQX with the in-process simulator.
"""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from starlette.types import ASGIApp, Receive, Scope, Send

from sentrel import simulator
from sentrel.control.dispatch import (
    BrokerSender,
    Senders,
    VendorSender,
    command_http,
)
from sentrel.control.tick import run_tick
from sentrel.db.session import system_session
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors.data import FakeConfig, FakeDevice
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from sentrel.vendors import pull
from sentrel.vendors.http import VendorHttp
from tests.conftest import TEST_COMMANDER_SECRET, auth_headers
from tests.emqx import Broker
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_integration,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)
from tests.test_vendor_e2e import serving

API = "/api/v1"
SECRET = "e2e-control-secret"
REF = "E2E_CONTROL_KEY"
CHANNELS: list[dict[str, object]] = [
    {"key": "control.setpoint", "dataType": "number", "unit": "°C"},
    {"key": "evaporator.temperature", "dataType": "number", "unit": "°C"},
    {"key": "compressor.running", "dataType": "boolean"},
    {"key": "defrost.active", "dataType": "boolean"},
]
COMMANDS: list[dict[str, Any]] = [
    {
        "name": "set_setpoint",
        "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}],
    },
    {"name": "start_defrost"},
]
POLL_TIMEOUT_S = 10


class CountCommands:
    """ASGI wrapper counting the command POSTs a fake cloud received."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.commands = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            self.commands += 1
        await self.app(scope, receive, send)


async def _typed_device_type(tenant: Any, name: str = "Fridge controller") -> Any:
    device_type = await make_device_type(tenant, name, CHANNELS, decoder="passthrough")
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS), "id": device_type.id},
        )
    return device_type


async def _put_lock(
    c: httpx.AsyncClient, headers: dict[str, str], site_id: Any, locked: bool
) -> None:
    r = await c.put(f"{API}/sites/{site_id}/write-lock", json={"locked": locked}, headers=headers)
    assert r.status_code == 200, r.text


async def _latest(c: httpx.AsyncClient, headers: dict[str, str], device_id: Any) -> dict[str, Any]:
    r = await c.get(f"{API}/devices/{device_id}/telemetry/latest", headers=headers)
    assert r.status_code == 200, r.text
    return {x["key"]: x["value"] for x in r.json()["readings"]}


async def test_e2e_vendor_command_end_to_end(
    app: ASGIApp, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(f"SENTREL_VENDOR_SECRET_{REF}", SECRET)
    now = datetime.now(UTC).replace(microsecond=0)
    fake = fake_chillnet.create_app(
        FakeConfig(secret=SECRET, devices=[FakeDevice(vendor_id="cn-fridge-1", kind="fridge")]),
        clock=lambda: now,
    )
    counted = CountCommands(fake)
    async with serving(counted) as cloud:  # type: ignore[arg-type]
        tenant = await make_tenant("acme")
        site = await make_site(tenant)  # locked, as every site is made
        zone = await make_zone(site)
        device_type = await _typed_device_type(tenant)
        integration = await make_integration(
            tenant, vendor="chillnet", base_url=cloud.url, credential_ref=REF
        )
        gateway = await make_gateway(site, kind="vendor_cloud", integration=integration)
        device = await make_device(zone, device_type, "cn-fridge-1", "Fridge", gateway=gateway)
        admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
        operator = await make_user("operator@acme.example", tenant=tenant, role="operator")
        admin_h, op_h = auth_headers(admin, tenant), auth_headers(operator, tenant)
        inner = app.app  # type: ignore[attr-defined]
        assert isinstance(inner, FastAPI)
        async with httpx.AsyncClient() as vendor_client:
            inner.state.senders = Senders(
                broker=None, vendor=VendorSender(command_http(vendor_client))
            )
            body = {"name": "set_setpoint", "params": {"value": -18}}
            url = f"{API}/devices/{device.id}/commands"

            # Locked by default: refused, and the cloud saw nothing.
            r = await client.post(url, json=body, headers=op_h)
            assert r.status_code == 409, r.text
            assert counted.commands == 0

            await _put_lock(client, admin_h, site.id, False)
            r = await client.post(url, json=body, headers=op_h)
            assert r.status_code == 201, r.text
            assert r.json()["status"] == "dispatched"
            assert counted.commands == 1

            # The fake applies a setpoint from the next 60 s slot on; the pull reads it back.
            later = now + timedelta(minutes=2)
            async with httpx.AsyncClient(timeout=5) as pull_client:
                counts = await pull.pull_due(later, http=VendorHttp(pull_client))
            assert counts.ok == 1
            assert (await _latest(client, op_h, device.id))["control.setpoint"] == -18

            await _put_lock(client, admin_h, site.id, True)
            r = await client.post(url, json=body, headers=op_h)
            assert r.status_code == 409, r.text
            assert r.json()["error"]["code"] == "site_write_locked"
            assert counted.commands == 1  # exactly the one


@pytest.mark.e2e
async def test_e2e_tick_drives_broker_device(
    broker: Broker, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant, timezone="UTC")
    async with system_session() as s:
        await s.execute(
            text("update sites set write_locked = false where id = :id"), {"id": site.id}
        )
    zone = await make_zone(site)
    device_type = await _typed_device_type(tenant)
    device = await make_device(zone, device_type, "rc-1")  # self-reporting gateway
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    headers = auth_headers(admin, tenant)

    now = datetime.now(UTC).replace(second=30, microsecond=0)
    step_at = (now - timedelta(minutes=1)).astimezone(UTC).strftime("%H:%M")
    # A step one minute before now is the latest crossed boundary (a step just after midnight
    # still counts: yesterday's candidates are tried too), so the tick fires it.
    profile = await client.post(
        f"{API}/control-profiles",
        json={
            "name": "Test plan",
            "deviceTypeId": str(device_type.id),
            "steps": [{"at": step_at, "command": "set_setpoint", "params": {"value": -21}}],
        },
        headers=headers,
    )
    assert profile.status_code == 201, profile.text
    schedule = await client.post(
        f"{API}/zone-schedules",
        json={"zoneId": str(zone.id), "profileId": profile.json()["id"]},
        headers=headers,
    )
    assert schedule.status_code == 201, schedule.text

    password = (
        await client.post(f"{API}/gateways/{device.gateway_id}/broker-credentials", headers=headers)
    ).json()["password"]
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=device.gateway_id,
                kind="self_reporting",
                password=password,
                devices=[
                    SimDevice(
                        external_id="rc-1",
                        decoder="passthrough",
                        channels=[
                            SimChannel(key="control.setpoint", data_type="number"),
                            SimChannel(key="defrost.active", data_type="boolean"),
                        ],
                    )
                ],
            )
        ],
    )
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    async with httpx.AsyncClient() as http:
        senders = Senders(
            broker=BrokerSender(broker.url, TEST_COMMANDER_SECRET, connect_timeout_s=2.0),
            vendor=VendorSender(command_http(http)),
        )
        running = asyncio.create_task(simulator.run(config, interval_s=0.3, seed=5))
        try:
            deadline = time.monotonic() + POLL_TIMEOUT_S
            while (await _latest(client, headers, device.id)).get("control.setpoint") is None:
                assert time.monotonic() < deadline, "the simulator never reported"
                await asyncio.sleep(0.2)

            counts = await run_tick(now, senders=senders)
            assert (counts.fired, counts.commands, counts.dispatched) == (1, 1, 1)

            while (await _latest(client, headers, device.id)).get("control.setpoint") != -21:
                assert time.monotonic() < deadline, "the setpoint never arrived"
                await asyncio.sleep(0.2)
            again = await run_tick(now + timedelta(seconds=10), senders=senders)
            assert again.fired == 0
        finally:
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
