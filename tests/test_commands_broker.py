"""The broker path: a command published to the device's downlink topic.

The unit-level failure test needs no broker; the ``e2e`` tests run against EMQX (one container
per test session, see ``tests/emqx.py``) with the simulator listening as the device's gateway.
"""

import asyncio
import json
import time
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

import aiomqtt
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from starlette.types import ASGIApp

from sentrel import simulator
from sentrel.broker.topics import (
    COMMANDER_CLIENT_PREFIX,
    COMMANDER_USERNAME,
    DOWNLINK_FILTER,
    downlink_topic,
    uplink_topic,
)
from sentrel.control import commands
from sentrel.control.dispatch import (
    BrokerSender,
    BrokerSendError,
    Senders,
    SendTarget,
    VendorSender,
    command_http,
)
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from sentrel.tenancy.models import Tenant
from tests.conftest import TEST_COMMANDER_SECRET, auth_headers
from tests.emqx import Broker
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"
POLL_TIMEOUT_S = 10
QUIET_WINDOW_S = 2
CHANNELS: list[dict[str, object]] = [
    {"key": "control.setpoint", "dataType": "number", "unit": "°C"},
    {"key": "defrost.active", "dataType": "boolean"},
]
COMMANDS: list[dict[str, Any]] = [
    {
        "name": "set_setpoint",
        "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}],
    },
    {"name": "start_defrost"},
]
SETPOINT = {"name": "set_setpoint", "params": {"value": -19.5}}


@dataclass
class World:
    tenant: Tenant
    device: Device
    gateway_id: UUID
    headers: dict[str, str]
    admin_headers: dict[str, str]
    site_id: UUID
    sim_device: SimDevice


async def _lock(site_id: UUID, locked: bool) -> None:
    async with system_session() as s:
        await s.execute(
            text("update sites set write_locked = :l where id = :id"), {"l": locked, "id": site_id}
        )


async def _world(app: ASGIApp, broker_url: str) -> World:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    await _lock(site.id, False)
    zone = await make_zone(site)
    device_type = await make_device_type(tenant, "Controller", CHANNELS, decoder="passthrough")
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS), "id": device_type.id},
        )
    device = await make_device(zone, device_type, "rc-1")  # self-reporting gateway
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    http = httpx.AsyncClient()
    inner.state.senders = Senders(
        broker=BrokerSender(broker_url, TEST_COMMANDER_SECRET, connect_timeout_s=2.0),
        vendor=VendorSender(command_http(http)),
    )
    user = await make_user("operator@acme.example", tenant=tenant, role="operator")
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    sim = SimDevice(
        external_id="rc-1",
        decoder="passthrough",
        channels=[
            SimChannel(key="control.setpoint", data_type="number"),
            SimChannel(key="defrost.active", data_type="boolean"),
        ],
    )
    return World(
        tenant,
        device,
        device.gateway_id,
        auth_headers(user, tenant),
        auth_headers(admin, tenant),
        site.id,
        sim,
    )


async def _issue(c: httpx.AsyncClient, w: World, body: dict[str, Any]) -> httpx.Response:
    return await c.post(f"{API}/devices/{w.device.id}/commands", json=body, headers=w.headers)


async def test_broker_sender_error_becomes_rejected_transient(
    app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, "mqtt://127.0.0.1:1")  # nothing listens there
    r = await _issue(client, w, SETPOINT)
    assert r.status_code == 201, r.text
    out = r.json()
    assert (out["status"], out["retryable"]) == ("rejected", True)
    assert out["error"] == {"class": "transient", "message": commands.MESSAGES["transient"]}
    assert "127.0.0.1" not in json.dumps(out)


class _FakeClient:
    """An aiomqtt.Client stand-in: the PUBACK succeeds, the disconnect then fails."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._client = _FakePaho()

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def publish(self, *args: Any, **kwargs: Any) -> None:
        self._client.on_publish(self, None, 1, 0, None)

    async def __aexit__(self, *args: Any) -> None:
        raise aiomqtt.MqttError("disconnect failed")


class _FakePaho:
    def on_publish(self, *args: Any) -> None:
        return None


async def test_failed_disconnect_after_puback_still_counts_as_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(aiomqtt, "Client", _FakeClient)
    sender = BrokerSender("mqtt://127.0.0.1:1", "secret")
    assert await sender.send(_target(uuid4())) is None


# ---- end to end, against EMQX ------------------------------------------------------------


async def _password(client: httpx.AsyncClient, w: World, gateway_id: UUID) -> str:
    r = await client.post(
        f"{API}/gateways/{gateway_id}/broker-credentials", headers=w.admin_headers
    )
    assert r.status_code == 201, r.text
    return str(r.json()["password"])


async def _latest(client: httpx.AsyncClient, w: World) -> dict[str, Any]:
    r = await client.get(f"{API}/devices/{w.device.id}/telemetry/latest", headers=w.headers)
    assert r.status_code == 200, r.text
    return {x["key"]: x["value"] for x in r.json()["readings"]}


async def _until(client: httpx.AsyncClient, w: World, done: Any) -> dict[str, Any]:
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while not done(values := await _latest(client, w)):
        assert time.monotonic() < deadline, f"never reached: {values}"
        await asyncio.sleep(0.2)
    return values


@pytest.mark.e2e
async def test_e2e_broker_command_reaches_simulated_device(
    broker: Broker, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, broker.url)
    password = await _password(client, w, w.gateway_id)
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=w.gateway_id,
                kind="self_reporting",
                password=password,
                devices=[w.sim_device],
            )
        ],
    )
    running = asyncio.create_task(simulator.run(config, interval_s=0.3, seed=5))
    try:
        # The simulator subscribes before its first uplink, so a first reading means it listens.
        await _until(client, w, lambda v: v.get("control.setpoint") is not None)

        r = await _issue(client, w, SETPOINT)
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "dispatched", r.json()
        assert r.json()["vendorRef"] is None

        values = await _until(client, w, lambda v: v.get("control.setpoint") == -19.5)
        assert values["control.setpoint"] == -19.5
        await asyncio.sleep(1.2)  # held through later ticks
        assert (await _latest(client, w))["control.setpoint"] == -19.5

        r = await _issue(client, w, {"name": "start_defrost"})
        assert r.json()["status"] == "dispatched", r.json()
        await _until(client, w, lambda v: v.get("defrost.active") is True)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running


async def _granted(mqtt: aiomqtt.Client, topic_filter: str) -> bool:
    codes = await mqtt.subscribe(topic_filter, qos=1)
    return all((c if isinstance(c, int) else c.value) < 0x80 for c in codes)


async def _drain(mqtt: aiomqtt.Client, window_s: float) -> list[str]:
    topics: list[str] = []

    async def read() -> None:
        async for message in mqtt.messages:
            topics.append(str(message.topic))

    try:
        await asyncio.wait_for(read(), window_s)
    except TimeoutError:
        pass
    return topics


@pytest.mark.e2e
async def test_e2e_gateway_cannot_publish_downlink_or_read_other_gateway(
    broker: Broker, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, broker.url)
    site = await make_site(w.tenant, "other")
    other = await make_gateway(site, "Gateway B")
    own_password = await _password(client, w, w.gateway_id)
    other_password = await _password(client, w, other.id)
    own_topic = downlink_topic(w.gateway_id, "rc-1")
    other_topic = downlink_topic(other.id, "rc-1")
    commander = BrokerSender(broker.url, TEST_COMMANDER_SECRET, connect_timeout_s=2.0)

    async with (
        broker.client(str(w.gateway_id), own_password) as own,
        broker.client(str(other.id), other_password) as theirs,
    ):
        assert await _granted(own, own_topic) is True
        assert await _granted(theirs, f"sentrel/gw/{other.id}/down/+") is True
        # Refused: another gateway's downlink, and a wildcard over every gateway.
        assert await _granted(own, f"sentrel/gw/{other.id}/down/+") is False
        assert await _granted(own, DOWNLINK_FILTER) is False
        assert await _granted(own, f"sentrel/gw/{other.id}/down/#") is False

        # A gateway publishing a downlink (its own, or another's) reaches nobody.
        await theirs.publish(own_topic, b'{"name": "start_defrost"}', qos=1)
        await own.publish(other_topic, b'{"name": "start_defrost"}', qos=1)
        await own.publish(own_topic, b'{"name": "start_defrost"}', qos=1)
        # The commander's publish does arrive, and only at the addressed gateway.
        await commander.send(_target(other.id))

        assert await _drain(own, QUIET_WINDOW_S) == []
        assert await _drain(theirs, 0.5) == [other_topic]


async def _puback_code(mqtt: aiomqtt.Client, topic: str) -> int:
    """The reason code of the PUBACK for one QoS 1 publish (aiomqtt does not surface it)."""
    codes: list[int] = []
    paho = mqtt._client
    original = paho.on_publish

    def record(*args: Any) -> None:
        code = args[3]
        codes.append(code if isinstance(code, int) else code.value)
        assert original is not None
        original(*args)

    paho.on_publish = record
    await mqtt.publish(topic, b"{}", qos=1)
    return codes[0]


@pytest.mark.e2e
async def test_e2e_commander_is_exact_and_refused_publish_is_a_send_error(
    broker: Broker,
) -> None:
    commander = broker.client(
        COMMANDER_USERNAME, TEST_COMMANDER_SECRET, COMMANDER_CLIENT_PREFIX + "acl"
    )
    gateway_id = uuid4()
    async with commander as mqtt:
        assert await _puback_code(mqtt, downlink_topic(gateway_id, "rc-1")) < 0x80
        assert await _puback_code(mqtt, uplink_topic(gateway_id, "rc-1")) >= 0x80
        # Not even under its own username: the rule that lets a gateway publish its own uplinks
        # must not reach the commander.
        assert await _puback_code(mqtt, uplink_topic(COMMANDER_USERNAME, "x")) >= 0x80
        assert await _granted(mqtt, DOWNLINK_FILTER) is False
        assert await _granted(mqtt, f"sentrel/gw/{gateway_id}/down/+") is False

    # A topic the ACL refuses (an external id with a "/" adds a level): the broker still sends
    # a PUBACK, with a failure code, and that must not count as an accepted command.
    sender = BrokerSender(broker.url, TEST_COMMANDER_SECRET, connect_timeout_s=2.0)
    refused = replace(_target(gateway_id), external_id="a/b")
    with pytest.raises(BrokerSendError):
        await sender.send(refused)
    assert await sender.send(_target(gateway_id)) is None


def _target(gateway_id: UUID) -> SendTarget:
    return SendTarget(
        command_id=uuid4(),
        tenant_id=uuid4(),
        gateway_id=gateway_id,
        external_id="rc-1",
        name="start_defrost",
        params={},
        transport="broker",
        integration=None,
    )


@pytest.mark.e2e
async def test_e2e_locked_site_broker_command_409_nothing_published(
    broker: Broker, app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app, broker.url)
    password = await _password(client, w, w.gateway_id)
    await _lock(w.site_id, True)
    async with broker.client(str(w.gateway_id), password) as mqtt:
        assert await _granted(mqtt, f"sentrel/gw/{w.gateway_id}/down/+") is True
        r = await _issue(client, w, SETPOINT)
        assert r.status_code == 409, r.text
        assert await _drain(mqtt, QUIET_WINDOW_S) == []
