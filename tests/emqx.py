"""One EMQX container per test session, shared by every end-to-end module.

Configured from the repository's ``docker/emqx`` files; MQTT (1883) and its WebSocket listener
(8083, ``/mqtt``) are both mapped. Its HTTP authentication calls the API
served in-process by uvicorn on ``0.0.0.0`` and reached from the container as
``host.docker.internal``. The forwarder runs as a task with its live MQTT loop, so every
message goes through it. The ``broker`` fixture is registered in ``tests/conftest.py``.
"""

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import aiomqtt
import pytest
import uvicorn
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.core.container import DockerContainer

from sentrel.broker.forwarder import run_forwarder
from sentrel.broker.topics import FORWARDER_CLIENT_PREFIX, FORWARDER_USERNAME
from sentrel.db import engine as db_engine
from sentrel.db.session import system_session
from sentrel.main import create_asgi_app
from sentrel.settings import Settings
from sentrel.telemetry.receptions import ReceptionRow

# compose.yaml runs the same image (tests/test_compose_config.py keeps them in step).
EMQX_IMAGE = (
    "emqx/emqx:5.8.9@sha256:35b46f7aa7a0d51f3959e4344221ac5ec7f948b03e43099286b6c40a07bb393b"
)
EMQX_CONFIG = Path(__file__).resolve().parent.parent / "docker" / "emqx"
BROKER_READY_TIMEOUT_S = 90


@dataclass(frozen=True)
class Broker:
    host: str
    port: int
    api_url: str = ""  # the in-process API, for what a device does over HTTP (blob uploads)
    ws_port: int = 0  # EMQX's WebSocket listener (8083 in the container)

    @property
    def url(self) -> str:
        return f"mqtt://{self.host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.ws_port}/mqtt"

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
    from tests.conftest import TEST_FORWARDER_SECRET  # conftest imports this module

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


@pytest.fixture(scope="session")
async def broker(
    test_settings: Settings, app_engine: AsyncEngine, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Broker]:
    from tests.conftest import TEST_BROKER_AUTH_SECRET  # conftest imports this module

    db_engine.configure(test_settings.database_url, app_engine)
    api_port = _free_port()
    # The local blob store signs URLs against api_url, so they must point at this server.
    served = test_settings.model_copy(
        update={
            "api_url": f"http://127.0.0.1:{api_port}",
            "blob_local_dir": str(tmp_path_factory.mktemp("blobs")),
        }
    )
    server = _InProcessServer(
        uvicorn.Config(create_asgi_app(served), host="0.0.0.0", port=api_port, log_level="warning")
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
        .with_exposed_ports(1883, 8083)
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
        broker = Broker(
            container.get_container_host_ip(),
            int(container.get_exposed_port(1883)),
            api_url=f"http://127.0.0.1:{api_port}",
            ws_port=int(container.get_exposed_port(8083)),
        )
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


async def settle_receptions(quiet_s: float = 1.0, timeout_s: float = 10.0) -> None:
    """Wait until the stored receptions stop changing for ``quiet_s``.

    The broker, forwarder and API outlive each test, so a QoS 1 uplink published just before a
    simulator stops can still be pushed (and retried) while the next test starts, racing the
    teardown's truncate. Call this after the simulator has stopped and before the test ends.
    """

    async def count() -> int:
        async with system_session() as db:
            return int(await db.scalar(select(func.count()).select_from(ReceptionRow)) or 0)

    deadline = time.monotonic() + timeout_s
    last, stable_since = await count(), time.monotonic()
    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        now_count = await count()
        if now_count != last:
            last, stable_since = now_count, time.monotonic()
        elif time.monotonic() - stable_since >= quiet_s:
            return
    raise AssertionError("receptions never settled after the simulator stopped")


async def stop_simulator(running: "asyncio.Task[None]") -> None:
    """Cancel a running simulator, then wait for its in-flight uplinks to be stored."""
    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await running
    await settle_receptions()
