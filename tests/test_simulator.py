"""The MQTT simulator's pure parts: value generation, payloads, radio properties, config."""

import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner as TyperRunner

from sentrel.cli import app as cli_app
from sentrel.scenarios import ScheduledScenario
from sentrel.simulator import (
    TINY_PNG,
    SimChannel,
    SimDevice,
    SimGateway,
    SimulatorConfig,
    _next_state,
    apply_command,
    build_payload,
    device_readings,
    generate_value,
    radio_properties,
    snapshot_event,
    snapshots_enabled,
)
from sentrel.telemetry.decoders import DECODERS

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

ROOM = SimDevice(
    external_id="rs-1",
    decoder="coldroom_v1",
    channels=[
        SimChannel(key="air.temperature", data_type="number"),
        SimChannel(key="air.humidity", data_type="number"),
        SimChannel(key="door.open", data_type="boolean"),
    ],
)
MIXED = SimDevice(
    external_id="pt-1",
    decoder="passthrough",
    channels=[
        SimChannel(key="control.setpoint", data_type="number"),
        SimChannel(key="cycle.count", data_type="integer"),
        SimChannel(key="defrost.active", data_type="boolean"),
        SimChannel(key="firmware", data_type="string"),
    ],
)


def _walk(data_type: str, key: str, steps: int, seed: int = 7) -> list[object]:
    rng = random.Random(seed)
    values: list[object] = []
    previous: object | None = None
    for _ in range(steps):
        previous = generate_value(data_type, key, previous, rng)
        values.append(previous)
    return values


def test_simulator_payloads() -> None:
    # Seeded: the same seed gives the same sequence.
    assert _walk("number", "air.temperature", 50) == _walk("number", "air.temperature", 50)
    assert _walk("number", "air.temperature", 50) != _walk("number", "air.temperature", 50, 8)

    # A number walks within 0.3 of a per-key base, and actually moves.
    numbers = _walk("number", "air.temperature", 500)
    assert all(isinstance(v, float) for v in numbers)
    floats = [float(v) for v in numbers]  # type: ignore[arg-type]
    assert max(floats) - min(floats) <= 0.6 + 1e-9
    assert len(set(floats)) > 10
    other = [float(v) for v in _walk("number", "air.humidity", 50)]  # type: ignore[arg-type]
    assert abs(sum(other) / len(other) - sum(floats) / len(floats)) > 1  # per-key base

    # A boolean flips with p = 0.02: some flips over 2000 ticks, but rarely.
    flags = _walk("boolean", "door.open", 2000)
    assert all(isinstance(v, bool) for v in flags)
    flips = sum(1 for a, b in zip(flags, flags[1:], strict=False) if a != b)
    assert 10 <= flips <= 90

    # An integer walks by exactly 1; a string is fixed.
    ints = _walk("integer", "cycle.count", 200)
    assert all(isinstance(v, int) and not isinstance(v, bool) for v in ints)
    assert all(abs(int(b) - int(a)) == 1 for a, b in zip(ints, ints[1:], strict=False))  # type: ignore[call-overload]
    assert len(set(_walk("string", "firmware", 20))) == 1

    # coldroom_v1: six bytes that decode back to the generated readings.
    rng = random.Random(3)
    readings = device_readings(ROOM, {}, rng)
    payload = build_payload(ROOM, readings)
    assert len(payload) == 6
    (sample,) = DECODERS["coldroom_v1"].decode(payload, NOW).samples
    assert sample.readings["door.open"] == readings["door.open"]
    assert sample.readings["air.temperature"] == pytest.approx(
        readings["air.temperature"], abs=0.01
    )
    assert sample.readings["air.humidity"] == pytest.approx(readings["air.humidity"], abs=0.1)

    # passthrough: the single-sample JSON, one value per channel of the type.
    readings = device_readings(MIXED, {}, random.Random(3))
    doc = json.loads(build_payload(MIXED, readings))
    assert doc == {"readings": readings}
    assert set(doc["readings"]) == {"control.setpoint", "cycle.count", "defrost.active", "firmware"}
    (sample,) = DECODERS["passthrough"].decode(build_payload(MIXED, readings), NOW).samples
    assert sample.ts == NOW

    # Readings continue from the previous tick's values.
    later = device_readings(MIXED, readings, random.Random(4))
    assert abs(int(later["cycle.count"]) - int(readings["cycle.count"])) == 1  # type: ignore[call-overload]

    # Radio properties of a physical gateway: rssi -110..-60, snr -5..12, as strings.
    for seed in range(200):
        props = radio_properties(random.Random(seed))
        assert set(props) == {"rssi", "snr"}
        assert -110 <= int(props["rssi"]) <= -60
        assert -5 <= float(props["snr"]) <= 12


def test_simulator_excursion_payload() -> None:
    rng = random.Random(5)
    readings = device_readings(ROOM, {}, rng, excursion=True)
    assert readings["air.temperature"] == 12.0
    assert readings["air.humidity"] != 12.0
    (sample,) = DECODERS["coldroom_v1"].decode(build_payload(ROOM, readings), NOW).samples
    assert sample.readings["air.temperature"] == 12.0

    # The excursion holds on later ticks, whatever the walk would do.
    later = device_readings(ROOM, readings, rng, excursion=True)
    assert later["air.temperature"] == 12.0

    # A JSON device with the channel gets it too; one without it is left alone.
    json_room = ROOM.model_copy(update={"decoder": "passthrough"})
    doc = json.loads(build_payload(json_room, device_readings(json_room, {}, rng, excursion=True)))
    assert doc["readings"]["air.temperature"] == 12.0
    assert "air.temperature" not in device_readings(MIXED, {}, rng, excursion=True)

    # Without the flag the walk stays near its base.
    assert device_readings(ROOM, {}, random.Random(5))["air.temperature"] < 4


def test_simulate_cli_rejects_an_unknown_excursion_device(tmp_path: Path) -> None:
    doc = {
        "brokerUrl": "mqtt://localhost:1883",
        "gateways": [
            {
                "gatewayId": str(uuid.uuid4()),
                "kind": "physical",
                "password": "gk_x",
                "devices": [{"externalId": "rs-1", "decoder": "coldroom_v1", "channels": []}],
            }
        ],
    }
    path = tmp_path / "sim.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    result = TyperRunner().invoke(
        cli_app, ["simulate", "--config", str(path), "--once", "--excursion", "nope"]
    )
    assert result.exit_code == 1
    assert "nope" in result.output


def test_simulator_config_round_trips(tmp_path: Path) -> None:
    gateway_id = uuid.uuid4()
    device_id = uuid.uuid4()
    zone_id = uuid.uuid4()
    site_id = uuid.uuid4()
    doc = {
        "brokerUrl": "mqtt://localhost:1883",
        "gateways": [
            {
                "gatewayId": str(gateway_id),
                "kind": "physical",
                "password": "gk_x",
                "devices": [
                    {
                        "externalId": "rs-1",
                        "decoder": "coldroom_v1",
                        "channels": [{"key": "air.temperature", "dataType": "number"}],
                        "deviceId": str(device_id),
                        "snapshotEvery": 3,
                        "zoneId": str(zone_id),
                        "everySeconds": 30,
                        "quiet": False,
                        "fixed": {"air.temperature": -200.0},
                        "siteId": str(site_id),
                        "floodOrder": None,
                    }
                ],
            }
        ],
        "scenarios": [
            {
                "name": "room-warming",
                "target": str(zone_id),
                "everyMinutes": 60,
                "durationMinutes": 15,
                "offsetMinutes": 0,
            }
        ],
    }
    path = tmp_path / "sim.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    config = SimulatorConfig.load(path)
    assert config.gateways == [
        SimGateway(
            gateway_id=gateway_id,
            kind="physical",
            password="gk_x",
            devices=[
                SimDevice(
                    external_id="rs-1",
                    decoder="coldroom_v1",
                    channels=[SimChannel(key="air.temperature", data_type="number")],
                    device_id=device_id,
                    snapshot_every=3,
                    zone_id=zone_id,
                    every_seconds=30,
                    fixed={"air.temperature": -200.0},
                    site_id=site_id,
                )
            ],
        )
    ]
    assert config.scenarios == [
        ScheduledScenario(
            name="room-warming", target=str(zone_id), every_minutes=60, duration_minutes=15
        )
    ]
    assert json.loads(config.model_dump_json(by_alias=True)) == doc


def test_simulate_cli_rejects_a_missing_or_invalid_config(tmp_path: Path) -> None:
    missing = TyperRunner().invoke(cli_app, ["simulate", "--config", str(tmp_path / "nope.json")])
    assert missing.exit_code == 1
    assert "Cannot read" in missing.output
    bad = tmp_path / "bad.json"
    bad.write_text('{"brokerUrl": 1}', encoding="utf-8")
    invalid = TyperRunner().invoke(cli_app, ["simulate", "--config", str(bad)])
    assert invalid.exit_code == 1
    assert "not a simulator config" in invalid.output


def _command(name: str, **params: object) -> bytes:
    return json.dumps({"commandId": str(uuid.uuid4()), "name": name, "params": params}).encode()


def test_apply_command_setpoint_defrost_and_garbage() -> None:
    rng = random.Random(3)
    state: dict[str, bool | int | float | str] = dict(device_readings(MIXED, {}, rng))
    assert apply_command(MIXED, state, _command("set_setpoint", value=-19.5)) is True
    assert state["control.setpoint"] == -19.5
    for _ in range(20):  # held: not random-walked back towards its base
        readings = device_readings(MIXED, state, rng)
        assert readings["control.setpoint"] == -19.5
        assert "hold:control.setpoint" not in readings
        state = dict(readings) | {k: v for k, v in state.items() if k.startswith("hold:")}

    state = {}
    assert apply_command(MIXED, state, _command("start_defrost")) is True
    assert device_readings(MIXED, state, rng)["defrost.active"] is True

    before = dict(state)
    for payload in (
        b"not json",
        b"[1]",
        b"[" * 100_000 + b"]" * 100_000,  # nested past the parser's recursion limit
        b'{"name": 5}',
        _command("reboot"),
        _command("set_setpoint", value="cold"),
        _command("set_setpoint", value=True),
        _command("set_setpoint"),
    ):
        assert apply_command(MIXED, state, payload) is False, payload
    assert state == before
    assert apply_command(ROOM, state, _command("set_setpoint", value=-19.5)) is False  # no channel
    assert state == before


def test_defrost_lasts_its_minutes_then_resumes_and_setpoint_stays_held() -> None:
    # A defrost holds for its minutes (30 by default), so a schedule's expected defrost can be
    # compared with what the controller measures; it used to last one uplink.
    rng = random.Random(4)
    now = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
    state: dict[str, bool | int | float | str] = {}
    apply_command(MIXED, state, _command("start_defrost"), now=now)
    apply_command(MIXED, state, _command("set_setpoint", value=-19.5), now=now)
    readings = device_readings(MIXED, state, rng, now=now)
    assert readings["defrost.active"] is True
    after = _next_state(state, readings)
    assert (
        device_readings(MIXED, after, rng, now=now + timedelta(minutes=29))["defrost.active"]
        is True
    )
    later = device_readings(MIXED, after, rng, now=now + timedelta(minutes=31))
    assert later["defrost.active"] is False
    assert after["control.setpoint"] == -19.5 and after["hold:control.setpoint"] is True


DEVICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
KEY = f"t/{uuid.uuid4()}/d/{DEVICE_ID}/2026/11/21/abc.png"


def _minted(upload: dict[str, object]) -> dict[str, object]:
    return {
        "key": KEY,
        "upload": upload,
        "expiresAt": "2026-11-21T12:05:00Z",
        "maxBytes": len(TINY_PNG),
    }


async def test_simulator_snapshot_flow_unit() -> None:
    assert TINY_PNG.startswith(b"\x89PNG\r\n\x1a\n")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/uploads"):
            upload = {
                "method": "PUT",
                "url": "https://store.example/blob/token",
                "headers": {"Content-Type": "image/png"},
                "fields": {},
            }
            return httpx.Response(201, json=_minted(upload))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        base_url="http://api.example", transport=httpx.MockTransport(handler)
    ) as http:
        event = await snapshot_event(http, "sk_test", DEVICE_ID, NOW)
    mint, put = seen
    assert mint.url == f"http://api.example/api/v1/devices/{DEVICE_ID}/uploads"
    assert mint.headers["authorization"] == "Bearer sk_test"
    assert json.loads(mint.content) == {"contentType": "image/png", "size": len(TINY_PNG)}
    assert (put.method, str(put.url)) == ("PUT", "https://store.example/blob/token")
    assert put.content == TINY_PNG
    assert put.headers["content-type"] == "image/png"
    assert "authorization" not in put.headers  # the service key never goes to the store
    assert event == {
        "type": "snapshot",
        "ts": NOW.isoformat(),
        "body": {"key": KEY, "contentType": "image/png", "size": len(TINY_PNG)},
    }


async def test_simulator_snapshot_post_form_puts_file_last() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/uploads"):
            upload = {
                "method": "POST",
                "url": "https://store.example/",
                "headers": {},
                "fields": {"key": KEY, "policy": "p"},
            }
            return httpx.Response(201, json=_minted(upload))
        return httpx.Response(204)

    async with httpx.AsyncClient(
        base_url="http://api.example", transport=httpx.MockTransport(handler)
    ) as http:
        assert await snapshot_event(http, "sk_test", DEVICE_ID, NOW) is not None
    form = seen[1].content
    assert form.index(b'name="key"') < form.index(b'name="policy"') < form.index(b'name="file"')
    assert TINY_PNG in form


@pytest.mark.parametrize("failing", ["mint", "upload"])
async def test_simulator_snapshot_failure_skips(failing: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/uploads"):
            if failing == "mint":
                return httpx.Response(403, json={})
            upload = {"method": "PUT", "url": "https://s.example/x", "headers": {}, "fields": {}}
            return httpx.Response(201, json=_minted(upload))
        return httpx.Response(403)

    async with httpx.AsyncClient(
        base_url="http://api.example", transport=httpx.MockTransport(handler)
    ) as http:
        assert await snapshot_event(http, "sk_test", DEVICE_ID, NOW) is None


def test_snapshots_only_for_the_json_decoder() -> None:
    assert snapshots_enabled(MIXED)
    assert not snapshots_enabled(ROOM)  # coldroom_v1 cannot carry an events payload


async def test_simulator_snapshot_bad_url_skips() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        upload = {"method": "PUT", "url": "http://[::1/x", "headers": {}, "fields": {}}
        return httpx.Response(201, json=_minted(upload))

    async with httpx.AsyncClient(
        base_url="http://api.example", transport=httpx.MockTransport(handler)
    ) as http:
        assert await snapshot_event(http, "sk_test", DEVICE_ID, NOW) is None
