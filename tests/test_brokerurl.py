"""Broker URLs: mqtt, mqtts, ws and wss, turned into the MQTT client's connection options."""

import ssl
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from sentrel import simulator
from sentrel.broker import forwarder
from sentrel.brokerurl import client_kwargs
from sentrel.control import dispatch
from sentrel.control.dispatch import BrokerSender, SendTarget
from sentrel.settings import Settings
from sentrel.simulator import SimDevice, SimGateway, SimulatorConfig

WSS = "wss://edge.example.com/mqtt"


@pytest.mark.parametrize(
    ("url", "host", "port", "transport"),
    [
        ("mqtt://broker:1883", "broker", 1883, "tcp"),
        ("mqtt://broker", "broker", 1883, "tcp"),
        ("mqtts://broker", "broker", 8883, "tcp"),
        ("mqtts://broker:18883", "broker", 18883, "tcp"),
        ("ws://broker", "broker", 80, "websockets"),
        ("ws://broker:8083", "broker", 8083, "websockets"),
        ("wss://mqtt.example.com", "mqtt.example.com", 443, "websockets"),
        ("wss://mqtt.example.com:8084", "mqtt.example.com", 8084, "websockets"),
    ],
)
def test_scheme_host_port_and_transport(url: str, host: str, port: int, transport: str) -> None:
    kwargs = client_kwargs(url)
    assert (kwargs["hostname"], kwargs["port"], kwargs["transport"]) == (host, port, transport)


def test_tcp_has_no_websocket_path() -> None:
    assert client_kwargs("mqtt://broker:1883")["websocket_path"] is None
    assert client_kwargs("mqtts://broker")["websocket_path"] is None


@pytest.mark.parametrize("url", ["ws://broker:8083", "ws://broker:8083/", "wss://broker"])
def test_websocket_path_defaults_to_mqtt(url: str) -> None:
    assert client_kwargs(url)["websocket_path"] == "/mqtt"


def test_websocket_path_is_the_url_path() -> None:
    assert client_kwargs("wss://edge.example.com/brokers/one")["websocket_path"] == "/brokers/one"


@pytest.mark.parametrize("url", ["mqtt://broker", "ws://broker:8083"])
def test_plain_schemes_carry_no_tls(url: str) -> None:
    assert client_kwargs(url)["tls_context"] is None


@pytest.mark.parametrize("url", ["mqtts://broker", "wss://broker"])
def test_tls_schemes_verify_the_server(url: str) -> None:
    context = client_kwargs(url)["tls_context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_scheme_is_case_insensitive() -> None:
    assert client_kwargs("WSS://broker")["transport"] == "websockets"


def test_no_host_means_localhost() -> None:
    assert client_kwargs("mqtt://:1883")["hostname"] == "localhost"


@pytest.mark.parametrize("url", ["tcp://broker:1883", "http://broker", "broker:1883", ""])
def test_unknown_scheme_is_refused_with_a_sentence(url: str) -> None:
    with pytest.raises(ValueError, match="mqtt://, mqtts://, ws:// or wss://"):
        client_kwargs(url)


@pytest.mark.parametrize("url", ["wss://gw-1:hunter2@edge.example.com", "mqtt://gw-1@broker"])
def test_credentials_in_the_url_are_refused_without_echoing_them(url: str) -> None:
    with pytest.raises(ValueError, match="credentials") as caught:
        client_kwargs(url)
    assert "hunter2" not in str(caught.value) and "gw-1" not in str(caught.value)


class _Captured(Exception):
    pass


class _Capture:
    """Stands in for ``aiomqtt.Client``: records the options it was built with, then stops."""

    seen: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        _Capture.seen.append(kwargs)
        raise _Captured


@pytest.fixture
def captured() -> list[dict[str, Any]]:
    _Capture.seen = []
    return _Capture.seen


def _assert_websockets(kwargs: dict[str, Any]) -> None:
    assert (kwargs["hostname"], kwargs["port"]) == ("edge.example.com", 443)
    assert kwargs["transport"] == "websockets"
    assert kwargs["websocket_path"] == "/mqtt"
    assert isinstance(kwargs["tls_context"], ssl.SSLContext)


async def test_simulator_connects_over_websockets(captured: list[dict[str, Any]]) -> None:
    config = SimulatorConfig(
        broker_url=WSS,
        gateways=[
            SimGateway(
                gateway_id=uuid.uuid4(),
                kind="self_reporting",
                password="gk_x",
                devices=[SimDevice(external_id="rs-1", decoder="passthrough", channels=[])],
            )
        ],
    )
    with pytest.raises(_Captured):
        await simulator.run(config, once=True, retry=False, client_factory=_Capture)
    (kwargs,) = captured
    _assert_websockets(kwargs)
    assert kwargs["username"] == kwargs["identifier"]


async def test_simulator_refuses_an_unknown_scheme_before_connecting(
    captured: list[dict[str, Any]],
) -> None:
    config = SimulatorConfig(broker_url="tcp://broker:1883", gateways=[])
    with pytest.raises(ValueError, match="wss://"):
        await simulator.run(config, once=True, retry=False, client_factory=_Capture)
    assert captured == []


async def test_forwarder_connects_over_websockets(
    captured: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(forwarder.aiomqtt, "Client", _Capture)
    settings = Settings(_env_file=None, broker_url=WSS)
    async with httpx.AsyncClient() as http:
        consumer = forwarder.Forwarder(
            api_url="http://api.invalid",
            secret="made-up",
            client=http,
            dead_letter=tmp_path / "dead.jsonl",
        )
        with pytest.raises(_Captured):
            await forwarder._consume(settings, consumer)
    (kwargs,) = captured
    _assert_websockets(kwargs)


async def test_commander_connects_over_websockets(
    captured: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dispatch.aiomqtt, "Client", _Capture)
    sender = BrokerSender(WSS, "made-up", connect_timeout_s=2.0)
    target = SendTarget(
        command_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        gateway_id=uuid.uuid4(),
        external_id="rc-1",
        name="start_defrost",
        params={},
        transport="broker",
        integration=None,
    )
    with pytest.raises(_Captured):
        await sender.send(target)
    (kwargs,) = captured
    _assert_websockets(kwargs)
    assert kwargs["timeout"] == 2.0


def test_commander_refuses_an_unknown_scheme_at_startup() -> None:
    with pytest.raises(ValueError, match="wss://"):
        BrokerSender("tcp://broker:1883", "made-up")
