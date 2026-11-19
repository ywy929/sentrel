"""The forwarder: envelope shape, bounded retry, dead letter, and a round trip to the real app."""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiomqtt
import httpx
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.broker.forwarder import RETRY_DELAYS, Forwarder, build_envelope, subscribe_uplinks
from sentrel.broker.topics import uplink_topic
from sentrel.telemetry.decoders import encode_coldroom_v1
from tests.conftest import TEST_FORWARDER_SECRET
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_zone,
)

GATEWAY = uuid.UUID("3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f")
TOPIC = uplink_topic(GATEWAY, "dev-1")
NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _envelope() -> dict[str, object]:
    env = build_envelope(
        topic=TOPIC, payload=b"\x00\x01", received_at=NOW, user_properties={}, message_id="abc"
    )
    assert env is not None
    return env


class Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _forwarder(
    handler: httpx.MockTransport, tmp_path: Path, sleeps: Sleeps
) -> tuple[Forwarder, Path]:
    dead = tmp_path / "sub" / "dead.jsonl"
    client = httpx.AsyncClient(transport=handler)
    return (
        Forwarder(
            api_url="http://api", secret="s3cret", client=client, dead_letter=dead, sleep=sleeps
        ),
        dead,
    )


def test_build_envelope_round_trips_payload_and_attributes() -> None:
    payload = bytes(range(256))
    env = build_envelope(
        topic=TOPIC,
        payload=payload,
        received_at=NOW,
        user_properties={"rssi": "-70", "snr": "6.5", "other": "x"},
        message_id="abc123",
    )
    assert env is not None
    message = env["message"]
    assert isinstance(message, dict)
    assert base64.b64decode(message["data"], validate=True) == payload
    assert message["messageId"] == "abc123"
    assert message["attributes"] == {
        "gatewayId": str(GATEWAY),
        "externalId": "dev-1",
        "receivedAt": NOW.isoformat(),
        "rssi": "-70",
        "snr": "6.5",
    }


def test_build_envelope_rejects_bad_topic() -> None:
    for topic in ("sentrel/gw/nope/up/dev-1", "other/topic", f"sentrel/gw/{GATEWAY}/down/dev-1"):
        assert (
            build_envelope(
                topic=topic, payload=b"x", received_at=NOW, user_properties={}, message_id="m"
            )
            is None
        )


async def test_deliver_success_first_try(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"result": "stored"})

    sleeps = Sleeps()
    fwd, dead = _forwarder(httpx.MockTransport(handler), tmp_path, sleeps)
    assert await fwd.deliver(_envelope()) == "delivered"
    assert len(seen) == 1
    assert str(seen[0].url) == "http://api/internal/broker/push"
    assert seen[0].headers["authorization"] == "Bearer s3cret"
    assert json.loads(seen[0].content) == _envelope()
    assert sleeps.delays == []
    assert not dead.exists()


async def test_deliver_retries_5xx_then_succeeds(tmp_path: Path) -> None:
    replies = iter([503, 500, 200])
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(next(replies))

    sleeps = Sleeps()
    fwd, dead = _forwarder(httpx.MockTransport(handler), tmp_path, sleeps)
    assert await fwd.deliver(_envelope()) == "delivered"
    assert calls == 3
    assert sleeps.delays == [0.5, 1]
    assert not dead.exists()


async def test_deliver_exhausts_to_dead_letter(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    sleeps = Sleeps()
    fwd, dead = _forwarder(httpx.MockTransport(handler), tmp_path, sleeps)
    assert await fwd.deliver(_envelope()) == "exhausted"
    assert calls == 5
    assert sleeps.delays == list(RETRY_DELAYS) == [0.5, 1, 2, 4]
    [line] = dead.read_text().splitlines()
    record = json.loads(line)
    assert set(record) == {"at", "attempts", "error", "envelope"}
    assert record["attempts"] == 5
    assert "503" in record["error"]
    assert record["envelope"] == _envelope()
    datetime.fromisoformat(record["at"])


async def test_deliver_4xx_dead_letters_without_retry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    sleeps = Sleeps()
    fwd, dead = _forwarder(httpx.MockTransport(handler), tmp_path, sleeps)
    assert await fwd.deliver(_envelope()) == "rejected"
    assert calls == 1
    assert sleeps.delays == []
    [line] = dead.read_text().splitlines()
    record = json.loads(line)
    assert record["attempts"] == 1
    assert "401" in record["error"]
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_deliver_transport_error_retries(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ConnectError("refused")
        return httpx.Response(200)

    sleeps = Sleeps()
    fwd, dead = _forwarder(httpx.MockTransport(handler), tmp_path, sleeps)
    assert await fwd.deliver(_envelope()) == "delivered"
    assert calls == 3
    assert sleeps.delays == [0.5, 1]
    assert not dead.exists()


async def test_forwarder_to_real_app(
    app: ASGIApp, owner_conn: AsyncConnection, tmp_path: Path
) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(tenant, decoder="coldroom_v1")
    device = await make_device(zone, device_type, "dev-1", gateway=gateway)
    payload = encode_coldroom_v1(temperature=-18.5, humidity=62.3, door_open=True)
    received_at = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)
    env = build_envelope(
        topic=uplink_topic(gateway.id, "dev-1"),
        payload=payload,
        received_at=received_at,
        user_properties={"rssi": "-71"},
        message_id=uuid.uuid4().hex,
    )
    assert env is not None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        fwd = Forwarder(
            api_url="http://test",
            secret=TEST_FORWARDER_SECRET,
            client=client,
            dead_letter=tmp_path / "dead.jsonl",
        )
        assert await fwd.deliver(env) == "delivered"
    count = await owner_conn.scalar(
        text("select count(*) from telemetry where device_id = :d"), {"d": device.id}
    )
    assert count == 3
    assert not (tmp_path / "dead.jsonl").exists()


async def test_unwritable_dead_letter_does_not_raise(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")  # a file where the dead-letter directory should be

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    sleeps = Sleeps()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fwd = Forwarder(
        api_url="http://api",
        secret="s",
        client=client,
        dead_letter=blocker / "dead.jsonl",
        sleep=sleeps,
    )
    assert await fwd.deliver(_envelope()) == "exhausted"
    assert any("abc" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


async def test_unexpected_client_exception_is_retried_and_dead_lettered(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom")

    sleeps = Sleeps()
    fwd, dead = _forwarder(httpx.MockTransport(handler), tmp_path, sleeps)
    assert await fwd.deliver(_envelope()) == "exhausted"
    [line] = dead.read_text().splitlines()
    assert "boom" in json.loads(line)["error"]


class _FakeClient:
    def __init__(self, granted: list[object]) -> None:
        self._granted = granted

    async def subscribe(self, topic: str, qos: int = 0) -> list[object]:
        return self._granted


async def test_subscribe_failure_code_raises_and_is_not_logged_as_subscribed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="sentrel.forwarder")
    client = _FakeClient([ReasonCode(PacketTypes.SUBACK, identifier=0x87)])  # not authorized
    with pytest.raises(aiomqtt.MqttError):
        await subscribe_uplinks(client)  # type: ignore[arg-type]
    assert not any("subscribed to" in r.getMessage() for r in caplog.records)
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_subscribe_success_codes_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="sentrel.forwarder")
    await subscribe_uplinks(_FakeClient([ReasonCode(PacketTypes.SUBACK, identifier=1)]))  # type: ignore[arg-type]
    assert any("subscribed to" in r.getMessage() for r in caplog.records)
