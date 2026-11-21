"""The vendor path: a command sent through the fake chillnet cloud, in-process.

The fake runs through ``httpx.ASGITransport``; a counting transport in front of it records
every POST it received, so "sent once" is checked at the vendor, not in sentrel.
"""

import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from starlette.types import ASGIApp

from sentrel.control import commands
from sentrel.control.dispatch import (
    COMMAND_TIMEOUT_S,
    BrokerSender,
    IntegrationRef,
    SendConfigError,
    Senders,
    SendTarget,
    VendorSender,
    command_http,
)
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors.data import FakeConfig, FakeDevice
from sentrel.main import create_app
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from sentrel.vendors import pull
from sentrel.vendors.http import VendorHttp
from tests.conftest import auth_headers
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

API = "/api/v1"
NOW = datetime(2026, 11, 21, 9, 0, 30, tzinfo=UTC)
BASE = "http://chillnet.test"
SECRET = "chill-secret"
REF = "CHILL_KEY"
FRIDGE_CHANNELS: list[dict[str, object]] = [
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


class Clock:
    def __init__(self) -> None:
        self.at = NOW

    def __call__(self) -> datetime:
        return self.at


class Counting(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.posts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posts += 1
        return await self.inner.handle_async_request(request)


@dataclass
class World:
    tenant: Tenant
    gateway_id: uuid.UUID
    device: Device
    clock: Clock
    cloud: Counting
    client: httpx.AsyncClient
    headers: dict[str, str]


@pytest.fixture
def secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"SENTREL_VENDOR_SECRET_{REF}", SECRET)


async def _world(
    app: ASGIApp,
    *,
    fake_secret: str = SECRET,
    external_id: str = "fridge-1",
    rate_limit_per_s: float | None = None,
) -> World:
    clock = Clock()
    config = FakeConfig(
        secret=fake_secret,
        devices=[FakeDevice(vendor_id="fridge-1", kind="fridge")],
        rate_limit_per_s=rate_limit_per_s,
    )
    fake = fake_chillnet.create_app(config, clock=clock, monotonic=lambda: 0.0)
    cloud = Counting(httpx.ASGITransport(app=fake))
    client = httpx.AsyncClient(transport=cloud, base_url=BASE)
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    async with system_session() as s:
        await s.execute(
            text("update sites set write_locked = false where id = :id"), {"id": site.id}
        )
    zone = await make_zone(site)
    device_type = await make_device_type(tenant, "Fridge controller", FRIDGE_CHANNELS)
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS), "id": device_type.id},
        )
    integration = await make_integration(
        tenant, vendor="chillnet", base_url=BASE, credential_ref=REF
    )
    gateway = await make_gateway(site, kind="vendor_cloud", integration=integration)
    device = await make_device(zone, device_type, external_id, "Fridge", gateway=gateway)
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    inner.state.senders = Senders(broker=None, vendor=VendorSender(command_http(client)))
    user = await make_user("operator@acme.example", tenant=tenant, role="operator")
    return World(tenant, gateway.id, device, clock, cloud, client, auth_headers(user, tenant))


async def _command(c: httpx.AsyncClient, w: World, body: dict[str, Any]) -> dict[str, Any]:
    r = await c.post(f"{API}/devices/{w.device.id}/commands", json=body, headers=w.headers)
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


SETPOINT = {"name": "set_setpoint", "params": {"value": -18}}


async def test_vendor_command_dispatched_and_reading_reflects_setpoint(
    secret: None, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app)
    out = await _command(client, w, SETPOINT)
    assert out["status"] == "dispatched", out
    assert out["transport"] == "vendor_api"
    assert isinstance(out["vendorRef"], str) and out["vendorRef"]
    assert out["error"] is None and out["retryable"] is None
    assert w.cloud.posts == 1

    async def no_sleep(_: float) -> None:
        return None

    w.clock.at = NOW + timedelta(minutes=2)
    outcome = await pull.pull_gateway(
        w.tenant.id, w.gateway_id, now=w.clock.at, http=VendorHttp(w.client, sleep=no_sleep)
    )
    assert outcome.status == "ok"
    latest = await client.get(f"{API}/devices/{w.device.id}/telemetry/latest", headers=w.headers)
    values = {x["key"]: x["value"] for x in latest.json()["readings"]}
    assert values["control.setpoint"] == -18


async def test_vendor_429_rejected_retryable_with_retry_after_and_sent_once(
    secret: None, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, rate_limit_per_s=1)
    # Use up the second's budget with a read.
    read = await w.client.get(
        "/api/devices/fridge-1/samples",
        params={"from": int(NOW.timestamp())},
        headers={"X-Api-Key": SECRET},
    )
    assert read.status_code == 200
    out = await _command(client, w, SETPOINT)
    assert out["status"] == "rejected"
    assert out["retryable"] is True
    assert out["error"] == {
        "class": "transient",
        "message": commands.MESSAGES["transient"],
        "retryAfter": 1.0,
    }
    assert w.cloud.posts == 1  # never retried: a retried command could run twice


async def test_vendor_auth_rejected_not_retryable(
    secret: None, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, fake_secret="something-else")
    out = await _command(client, w, SETPOINT)
    assert (out["status"], out["retryable"]) == ("rejected", False)
    assert out["error"] == {"class": "auth", "message": commands.MESSAGES["auth"]}
    assert w.cloud.posts == 1


async def test_vendor_unknown_device_permanent_status_404(
    secret: None, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, external_id="ghost")
    out = await _command(client, w, {"name": "start_defrost"})
    assert (out["status"], out["retryable"]) == ("rejected", False)
    assert out["error"] == {
        "class": "permanent",
        "message": commands.MESSAGES["permanent"],
        "status": 404,
    }
    for leak in (BASE, "chillnet.test", SECRET, "HTTP"):
        assert leak not in json.dumps(out)


async def test_missing_secret_is_config(app: ASGIApp, client: httpx.AsyncClient) -> None:
    w = await _world(app)  # no SENTREL_VENDOR_SECRET_CHILL_KEY in the environment
    out = await _command(client, w, SETPOINT)
    assert (out["status"], out["retryable"]) == ("rejected", False)
    assert out["error"] == {"class": "config", "message": commands.MESSAGES["config"]}
    assert w.cloud.posts == 0


async def test_vendor_sender_config_errors(secret: None) -> None:
    async with httpx.AsyncClient() as c:
        sender = VendorSender(command_http(c))
        target = SendTarget(
            command_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            gateway_id=uuid.uuid4(),
            external_id="fridge-1",
            name="start_defrost",
            params={},
            transport="vendor_api",
            integration=IntegrationRef("no-such-vendor", BASE, REF),
        )
        with pytest.raises(SendConfigError):
            await sender.send(target)
        for integration in (None, IntegrationRef("chillnet", BASE, None)):
            with pytest.raises(SendConfigError):
                await sender.send(replace(target, integration=integration))


async def test_lifespan_builds_the_senders(test_settings: Settings) -> None:
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        senders = app.state.senders
        assert isinstance(senders, Senders)
        assert isinstance(senders.broker, BrokerSender)
        assert senders.broker.secret == test_settings.commander_secret
        assert isinstance(senders.vendor, VendorSender)
        http = senders.vendor.http
        assert http._max_retries == 0
        assert http._client.timeout.read == COMMAND_TIMEOUT_S
        client = http._client
    assert client.is_closed
