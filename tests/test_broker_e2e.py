"""The broker lane end to end: simulator or raw MQTT client -> EMQX -> forwarder -> API.

One EMQX container per module, configured from the repository's ``docker/emqx`` files. Its
HTTP authentication calls the API served in-process by uvicorn on ``0.0.0.0`` and reached from
the container as ``host.docker.internal``. The forwarder runs as a task with its live MQTT loop,
so every message here goes through it.
"""

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import aiomqtt
import httpx
import pytest
import uvicorn
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.core.container import DockerContainer

from sentrel import simulator
from sentrel.broker.forwarder import run_forwarder
from sentrel.broker.topics import FORWARDER_CLIENT_PREFIX, FORWARDER_USERNAME, uplink_topic
from sentrel.catalogue.models import DeviceType
from sentrel.db import engine as db_engine
from sentrel.devices.models import Device
from sentrel.main import create_asgi_app
from sentrel.settings import Settings
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig
from sentrel.telemetry.decoders import encode_coldroom_v1
from sentrel.tenancy.models import Tenant
from tests.conftest import (
    ROOT,
    TEST_BROKER_AUTH_SECRET,
    TEST_FORWARDER_SECRET,
    auth_headers,
)
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

EMQX_IMAGE = "emqx/emqx:5.8.9"
EMQX_CONFIG = ROOT / "docker" / "emqx"
BROKER_READY_TIMEOUT_S = 90
POLL_TIMEOUT_S = 10
REFUSAL_WINDOW_S = 3

CONTROLLER_CHANNELS: list[dict[str, object]] = [
    {"key": "control.setpoint", "dataType": "number", "unit": "°C"},
    {"key": "cycle.count", "dataType": "integer"},
    {"key": "defrost.active", "dataType": "boolean"},
    {"key": "firmware", "dataType": "string"},
]


@dataclass(frozen=True)
class Broker:
    host: str
    port: int

    @property
    def url(self) -> str:
        return f"mqtt://{self.host}:{self.port}"

    def client(self, username: str, password: str, identifier: str | None = None) -> aiomqtt.Client:
        return aiomqtt.Client(
            hostname=self.host,
            port=self.port,
            identifier=identifier if identifier is not None else username,
            username=username,
            password=password,
            protocol=aiomqtt.ProtocolVersion.V5,
            timeout=10,
        )


class _InProcessServer(uvicorn.Server):
    """Leaves the test process's signal handlers alone."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _Subscribed(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.event = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("subscribed to"):
            self.event.set()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return int(s.getsockname()[1])


def _logs(container: DockerContainer) -> str:
    out, err = container.get_logs()
    return (out + err).decode(errors="replace")[-4000:]


async def _wait_until_broker_admits_forwarder(broker: Broker, container: DockerContainer) -> None:
    """Connect as the forwarder until EMQX accepts: the listener is up and its callback to the
    API works. A blocked callback (host firewall) fails here, with the broker's log."""
    deadline = time.monotonic() + BROKER_READY_TIMEOUT_S
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            async with broker.client(
                FORWARDER_USERNAME, TEST_FORWARDER_SECRET, FORWARDER_CLIENT_PREFIX + "probe"
            ):
                return
        except aiomqtt.MqttError as exc:
            last = exc
            await asyncio.sleep(1)
    raise RuntimeError(f"EMQX never admitted the forwarder ({last!r}); log:\n{_logs(container)}")


@pytest.fixture(scope="module")
async def broker(
    test_settings: Settings, app_engine: AsyncEngine, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Broker]:
    db_engine.configure(test_settings.database_url, app_engine)
    api_port = _free_port()
    server = _InProcessServer(
        uvicorn.Config(
            create_asgi_app(test_settings), host="0.0.0.0", port=api_port, log_level="warning"
        )
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        if serving.done():
            serving.result()  # raises the startup error
        await asyncio.sleep(0.05)

    bearer = f"Bearer {TEST_BROKER_AUTH_SECRET}"
    headers = f'{{"content-type" = "application/json", "authorization" = "{bearer}"}}'
    container = (
        DockerContainer(EMQX_IMAGE)
        .with_exposed_ports(1883)
        .with_env(
            "EMQX_AUTHENTICATION__1__URL",
            f"http://host.docker.internal:{api_port}/internal/broker/authenticate",
        )
        .with_env("EMQX_AUTHENTICATION__1__HEADERS", headers)
        .with_volume_mapping(str(EMQX_CONFIG / "emqx.conf"), "/opt/emqx/etc/emqx.conf", "ro")
        .with_volume_mapping(str(EMQX_CONFIG / "acl.conf"), "/opt/emqx/etc/acl.conf", "ro")
        .with_kwargs(extra_hosts={"host.docker.internal": "host-gateway"})
    )
    forwarding: asyncio.Task[None] | None = None
    forwarder_log = logging.getLogger("sentrel.forwarder")
    subscribed = _Subscribed()
    level = forwarder_log.level
    try:
        await asyncio.to_thread(container.start)
        broker = Broker(container.get_container_host_ip(), int(container.get_exposed_port(1883)))
        await _wait_until_broker_admits_forwarder(broker, container)

        forwarder_log.addHandler(subscribed)
        forwarder_log.setLevel(logging.INFO)
        dead_letter = tmp_path_factory.mktemp("forwarder") / "dead-letter.jsonl"
        settings = test_settings.model_copy(
            update={
                "broker_url": broker.url,
                "api_url": f"http://127.0.0.1:{api_port}",
                "dead_letter_path": str(dead_letter),
            }
        )
        forwarding = asyncio.create_task(run_forwarder(settings))
        await asyncio.wait_for(subscribed.event.wait(), 30)
        yield broker
        assert not dead_letter.exists(), dead_letter.read_text()
    finally:
        if forwarding is not None:
            forwarding.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await forwarding
        forwarder_log.removeHandler(subscribed)
        forwarder_log.setLevel(level)
        server.should_exit = True
        await serving
        await asyncio.to_thread(container.stop)


@dataclass
class World:
    tenant: Tenant
    headers: dict[str, str]


@pytest.fixture
async def world() -> World:
    tenant = await make_tenant("acme")
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    return World(tenant, auth_headers(admin, tenant))


async def _credentials(client: httpx.AsyncClient, world: World, gateway_id: UUID) -> str:
    response = await client.post(
        f"/api/v1/gateways/{gateway_id}/broker-credentials", headers=world.headers
    )
    assert response.status_code == 201, response.text
    password = response.json()["password"]
    assert isinstance(password, str)
    return password


async def _latest(client: httpx.AsyncClient, world: World, device: Device) -> dict[str, Any]:
    response = await client.get(
        f"/api/v1/devices/{device.id}/telemetry/latest", headers=world.headers
    )
    assert response.status_code == 200, response.text
    return {r["key"]: r["value"] for r in response.json()["readings"]}


async def _receptions(
    client: httpx.AsyncClient, world: World, gateway_id: UUID
) -> list[dict[str, Any]]:
    response = await client.get(f"/api/v1/gateways/{gateway_id}/receptions", headers=world.headers)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert isinstance(items, list)
    return items


async def _poll_latest(client: httpx.AsyncClient, world: World, device: Device) -> dict[str, Any]:
    """The device's latest values once every channel has one (fails after 10 s)."""
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while True:
        values = await _latest(client, world, device)
        if all(v is not None for v in values.values()):
            return values
        assert time.monotonic() < deadline, f"no complete latest values: {values}"
        await asyncio.sleep(0.2)


async def _poll_receptions(
    client: httpx.AsyncClient, world: World, gateway_id: UUID
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while not (items := await _receptions(client, world, gateway_id)):
        assert time.monotonic() < deadline, "no reception logged"
        await asyncio.sleep(0.2)
    return items


def _sim_device(device: Device, device_type: DeviceType) -> SimDevice:
    return SimDevice(
        external_id=device.external_id,
        decoder=device_type.decoder,
        channels=[
            SimChannel(key=str(c["key"]), data_type=c["dataType"])  # type: ignore[arg-type]
            for c in device_type.channels
        ],
    )


async def test_e2e_coldroom_uplink_reaches_latest_and_reception_log(
    broker: Broker, client: httpx.AsyncClient, world: World
) -> None:
    site = await make_site(world.tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(world.tenant, decoder="coldroom_v1")
    device = await make_device(zone, device_type, "rs-1", gateway=gateway)
    password = await _credentials(client, world, gateway.id)
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=gateway.id,
                kind="physical",
                password=password,
                devices=[_sim_device(device, device_type)],
            )
        ],
    )

    await simulator.run(config, once=True, seed=1)

    values = await _poll_latest(client, world, device)
    assert set(values) == {"air.temperature", "air.humidity", "door.open"}
    assert isinstance(values["door.open"], bool)
    (reception,) = await _poll_receptions(client, world, gateway.id)
    assert reception["outcome"] == "stored"
    assert reception["externalId"] == "rs-1"
    assert reception["deviceId"] == str(device.id)
    assert reception["payloadSize"] == 6
    assert reception["accepted"] == 3
    assert -110 <= reception["rssi"] <= -60
    assert -5 <= reception["snr"] <= 12


async def test_e2e_passthrough_uplink(
    broker: Broker, client: httpx.AsyncClient, world: World
) -> None:
    site = await make_site(world.tenant)
    zone = await make_zone(site)
    device_type = await make_device_type(
        world.tenant, "Controller", CONTROLLER_CHANNELS, decoder="passthrough"
    )
    device = await make_device(zone, device_type, "rc-1")  # self-reporting
    password = await _credentials(client, world, device.gateway_id)
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=device.gateway_id,
                kind="self_reporting",
                password=password,
                devices=[_sim_device(device, device_type)],
            )
        ],
    )

    await simulator.run(config, once=True, seed=2)

    values = await _poll_latest(client, world, device)
    assert isinstance(values["control.setpoint"], float)
    assert isinstance(values["cycle.count"], int)
    assert isinstance(values["defrost.active"], bool)
    assert isinstance(values["firmware"], str)
    (reception,) = await _poll_receptions(client, world, device.gateway_id)
    assert reception["outcome"] == "stored"
    assert reception["accepted"] == 4
    assert reception["rssi"] is None and reception["snr"] is None


async def test_e2e_gateway_cannot_publish_on_another_gateways_topic(
    broker: Broker, client: httpx.AsyncClient, world: World
) -> None:
    site = await make_site(world.tenant)
    zone = await make_zone(site)
    device_type = await make_device_type(world.tenant, decoder="coldroom_v1")
    own_gateway = await make_gateway(site, "Gateway A")
    other_gateway = await make_gateway(site, "Gateway B")
    own = await make_device(zone, device_type, "dev-a", gateway=own_gateway)
    other = await make_device(zone, device_type, "dev-b", gateway=other_gateway)
    password = await _credentials(client, world, own_gateway.id)
    await _credentials(client, world, other_gateway.id)
    payload = encode_coldroom_v1(temperature=-18.0, humidity=55.0, door_open=False)

    async with broker.client(str(own_gateway.id), password) as mqtt:
        refused_at = time.monotonic()
        await mqtt.publish(uplink_topic(other_gateway.id, "dev-b"), payload, qos=1)
        # A later, permitted message from the same client: once it has arrived, the refused one
        # would have arrived too (one subscriber, in-order QoS 1 delivery from one publisher).
        await mqtt.publish(uplink_topic(own_gateway.id, "dev-a"), payload, qos=1)

    await _poll_latest(client, world, own)
    await asyncio.sleep(max(0.0, REFUSAL_WINDOW_S - (time.monotonic() - refused_at)))
    assert all(v is None for v in (await _latest(client, world, other)).values())
    assert await _receptions(client, world, other_gateway.id) == []
    (reception,) = await _receptions(client, world, own_gateway.id)
    assert reception["externalId"] == "dev-a"


def _connect_refused(exc: pytest.ExceptionInfo[aiomqtt.MqttError]) -> None:
    assert isinstance(exc.value, aiomqtt.MqttCodeError), exc.value
    # 0x86 bad user name or password / 0x87 not authorized (MQTT 5 CONNACK)
    rc = exc.value.rc
    assert getattr(rc, "value", rc) in (0x86, 0x87), exc.value


async def test_e2e_wrong_password_cannot_connect(
    broker: Broker, client: httpx.AsyncClient, world: World
) -> None:
    site = await make_site(world.tenant)
    gateway = await make_gateway(site)
    password = await _credentials(client, world, gateway.id)
    wrong = "gk_" + "x" * 43

    with pytest.raises(aiomqtt.MqttError) as refused:
        async with broker.client(str(gateway.id), wrong):
            pass
    _connect_refused(refused)
    with pytest.raises(aiomqtt.MqttError) as anonymous:
        async with aiomqtt.Client(broker.host, broker.port, protocol=aiomqtt.ProtocolVersion.V5):
            pass
    _connect_refused(anonymous)
    async with broker.client(str(gateway.id), password):  # the right one still works
        pass


async def test_e2e_rotated_secret_cannot_connect(
    broker: Broker, client: httpx.AsyncClient, world: World
) -> None:
    site = await make_site(world.tenant)
    gateway = await make_gateway(site)
    old = await _credentials(client, world, gateway.id)
    new = await _credentials(client, world, gateway.id)

    with pytest.raises(aiomqtt.MqttError) as refused:
        async with broker.client(str(gateway.id), old):
            pass
    _connect_refused(refused)
    async with broker.client(str(gateway.id), new):
        pass


async def test_e2e_undecodable_payload_logged_as_decode_error(
    broker: Broker, client: httpx.AsyncClient, world: World
) -> None:
    site = await make_site(world.tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(world.tenant, decoder="coldroom_v1")
    device = await make_device(zone, device_type, "rs-1", gateway=gateway)
    password = await _credentials(client, world, gateway.id)

    async with broker.client(str(gateway.id), password) as mqtt:
        await mqtt.publish(uplink_topic(gateway.id, "rs-1"), b"\x02 not six bytes", qos=1)

    (reception,) = await _poll_receptions(client, world, gateway.id)
    assert reception["outcome"] == "dropped"
    assert reception["reason"] == "decode_error"
    assert reception["deviceId"] == str(device.id)
    assert all(v is None for v in (await _latest(client, world, device)).values())
