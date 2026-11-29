"""Eastgate's simulator: a cadence per device, quiet cameras, a nonsense probe, power that follows
the compressor, energy that only grows, defrost that lasts its minutes, and the incidents."""

import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sentrel.scenarios import ScenarioRun, effects
from sentrel.simulator import (
    DEFROST_KEY,
    NO_EFFECTS,
    SimDevice,
    apply_command,
    apply_effects,
    compressor_running,
    device_readings,
    energy_at,
    publishes,
)
from tests.conftest import CliRunner

NOW = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)
PASSWORD = "seed-password-for-tests"


def _device(**over: object) -> SimDevice:
    base: dict[str, object] = {
        "externalId": "eastgate-f1-p01",
        "decoder": "passthrough",
        "channels": [{"key": "air.temperature", "dataType": "number"}],
    }
    base.update(over)
    return SimDevice.model_validate(base)


# ---- cadence and quiet devices ---------------------------------------------------------------


def test_a_device_publishes_once_every_its_seconds() -> None:
    probe = _device(everySeconds=30)
    published = [t for t in range(1, 61) if publishes(probe, t, 5.0, NO_EFFECTS)]
    assert len(published) == 10  # 300 s of 5 s ticks
    assert all(b - a == 6 for a, b in zip(published, published[1:], strict=False))


def test_devices_with_the_same_cadence_are_spread_across_ticks() -> None:
    probes = [_device(externalId=f"eastgate-f1-p{i:02d}", everySeconds=30) for i in range(1, 23)]
    first = {next(t for t in range(1, 7) if publishes(p, t, 5.0, NO_EFFECTS)) for p in probes}
    assert len(first) > 1


def test_without_a_cadence_a_device_publishes_every_tick() -> None:
    assert all(publishes(_device(), t, 5.0, NO_EFFECTS) for t in range(1, 5))


def test_a_quiet_device_never_publishes() -> None:
    assert not any(publishes(_device(quiet=True), t, 5.0, NO_EFFECTS) for t in range(1, 50))


# ---- values ----------------------------------------------------------------------------------


def test_a_fixed_reading_is_published_as_it_is() -> None:
    nonsense = _device(fixed={"air.temperature": -200.0})
    for _ in range(3):
        assert device_readings(nonsense, {}, random.Random(1), now=NOW)["air.temperature"] == -200.0


def test_power_follows_the_compressor() -> None:
    meter = _device(
        externalId="eastgate-f1-cm",
        channels=[
            {"key": "power", "dataType": "number"},
            {"key": "energy.total", "dataType": "number"},
        ],
    )
    for minute in range(0, 60):
        at = NOW + timedelta(minutes=minute)
        power = device_readings(meter, {}, random.Random(minute), now=at)["power"]
        assert isinstance(power, float)
        # Each meter's compressor has its own size: running is several times idle, whatever it is.
        if compressor_running("eastgate-f1-cm", at):
            assert power > 900
        else:
            assert power < 200
    assert any(compressor_running("eastgate-f1-cm", NOW + timedelta(minutes=m)) for m in range(60))
    assert not all(
        compressor_running("eastgate-f1-cm", NOW + timedelta(minutes=m)) for m in range(60)
    )


def test_energy_only_grows_and_is_the_same_live_and_backfilled() -> None:
    meter = _device(
        externalId="eastgate-f1-cm", channels=[{"key": "energy.total", "dataType": "number"}]
    )
    values = [
        device_readings(meter, {}, random.Random(i), now=NOW + timedelta(minutes=i))["energy.total"]
        for i in range(0, 600, 7)
    ]
    assert values == sorted(values) and values[0] < values[-1]
    assert values[0] == round(energy_at("eastgate-f1-cm", NOW), 2)


def test_defrost_lasts_its_minutes() -> None:
    controller = _device(
        externalId="eastgate-f1-ctl",
        channels=[{"key": DEFROST_KEY, "dataType": "boolean"}],
    )
    state: dict[str, object] = {}
    assert apply_command(
        controller, state, json.dumps({"name": "start_defrost", "params": {}}).encode(), now=NOW
    )  # type: ignore[arg-type]

    def at(minutes: int) -> dict[str, object]:
        return dict(
            device_readings(
                controller, state, random.Random(0), now=NOW + timedelta(minutes=minutes)
            )
        )

    assert at(1)[DEFROST_KEY] is True
    assert at(29)[DEFROST_KEY] is True
    assert at(31)[DEFROST_KEY] is False
    apply_command(
        controller,
        state,
        json.dumps({"name": "start_defrost", "params": {"minutes": 45}}).encode(),
        now=NOW,
    )  # type: ignore[arg-type]
    assert at(40)[DEFROST_KEY] is True


# ---- incidents -------------------------------------------------------------------------------


def _run(name: str, target: str, minutes: int = 30) -> ScenarioRun:
    return ScenarioRun(
        name=name, target=target, started_at=NOW, ends_at=NOW + timedelta(minutes=minutes)
    )  # type: ignore[arg-type]


def test_a_silent_probe_publishes_nothing_while_its_run_lasts() -> None:
    probe = _device(everySeconds=30)
    fx = effects([_run("probe-silent", "eastgate-f1-p01")], NOW + timedelta(minutes=1), tick_s=5.0)
    assert not any(publishes(probe, t, 5.0, fx) for t in range(1, 20))
    other = _device(externalId="eastgate-f1-p02")
    assert publishes(other, 1, 5.0, fx)


def test_a_controller_defrosts_outside_its_schedule() -> None:
    controller = _device(
        externalId="eastgate-f2-ctl", channels=[{"key": DEFROST_KEY, "dataType": "boolean"}]
    )
    fx = effects(
        [_run("defrost-off-schedule", "eastgate-f2-ctl")], NOW + timedelta(minutes=1), tick_s=5.0
    )
    assert apply_effects(controller, {DEFROST_KEY: False}, fx)[DEFROST_KEY] is True


def test_a_door_flood_opens_twelve_doors_inside_five_minutes() -> None:
    site = str(uuid.uuid4())
    doors = [
        _device(
            externalId=f"eastgate-d{i:02d}",
            siteId=site,
            floodOrder=i,
            channels=[{"key": "door.open", "dataType": "boolean"}],
        )
        for i in range(12)
    ]
    late = _device(
        externalId="eastgate-dx",
        siteId=site,
        floodOrder=None,
        channels=[{"key": "door.open", "dataType": "boolean"}],
    )

    def open_at(seconds: int) -> list[object]:
        fx = effects([_run("door-flood", site, 10)], NOW + timedelta(seconds=seconds), tick_s=5.0)
        return [apply_effects(d, {"door.open": False}, fx)["door.open"] for d in doors]

    assert open_at(0).count(True) == 1
    assert 1 < open_at(150).count(True) < 12
    assert open_at(300).count(True) == 12
    fx = effects([_run("door-flood", site, 10)], NOW + timedelta(minutes=6), tick_s=5.0)
    assert apply_effects(late, {"door.open": False}, fx)["door.open"] is False


def test_eastgates_doors_stay_shut_unless_an_incident_opens_them() -> None:
    """A door flipping at random on 240 devices raised about 260 alarms an hour: the flood rule
    fired all day and the incidents could not be told from the noise."""
    from sentrel import eastgate as eastgate_module

    site = str(uuid.uuid4())
    entries: list[dict[str, object]] = [
        {"externalId": "eastgate-f1-rs-01"},
        {"externalId": "eastgate-f1-door-1"},
        {"externalId": "eastgate-f1-rs-07"},
    ]
    eastgate_module.simulate(entries)
    door = [
        {"key": "door.open", "dataType": "boolean"},
        {"key": "air.temperature", "dataType": "number"},
    ]
    probe = _device(**entries[0], siteId=site, channels=door)
    sensor = _device(**entries[1], siteId=site, channels=door)
    nonsense = _device(**entries[2], siteId=site, channels=door)
    rng = random.Random(7)
    state: dict[str, object] = {}
    for _ in range(500):
        for d in (probe, sensor):
            assert device_readings(d, state, rng, now=NOW)["door.open"] is False
    assert device_readings(nonsense, {}, rng, now=NOW)["air.temperature"] == -200.0
    held = effects([_run("door-left-open", "eastgate-f1-rs-01", 10)], NOW, tick_s=5.0)
    shut = device_readings(probe, {}, rng, now=NOW)
    assert apply_effects(probe, shut, held)["door.open"] is True
    flood = effects([_run("door-flood", site, 10)], NOW + timedelta(minutes=6), tick_s=5.0)
    assert (
        apply_effects(sensor, device_readings(sensor, {}, rng, now=NOW), flood)["door.open"] is True
    )


# ---- Eastgate's config -----------------------------------------------------------------------


async def test_eastgates_simulator_config_holds_its_cadence_cameras_and_incidents(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    path = tmp_path / "simulator.json"
    result = await cli_runner.invoke(["seed", "--eastgate", "--simulator-config", str(path)])
    assert result.exit_code == 0, result.output
    config = json.loads(path.read_text(encoding="utf-8"))
    eastgate = [
        d
        for g in config["gateways"]
        for d in g["devices"]
        if d["externalId"].startswith("eastgate-")
    ]
    by_id = {d["externalId"]: d for d in eastgate}
    probes = [d for d in eastgate if "-rs-" in d["externalId"]]
    assert probes and all(d["everySeconds"] == 30 for d in probes)
    cameras = [d for d in eastgate if d["externalId"].endswith("-cam")]
    assert cameras and all(d["quiet"] is True for d in cameras)
    temperature = [d["externalId"] for d in eastgate if "air.temperature" in d.get("fixed", {})]
    assert temperature == ["eastgate-f1-rs-07"]
    assert all(d["fixed"]["door.open"] is False for d in eastgate if "fixed" in d)
    assert sum(1 for d in eastgate if d.get("floodOrder") is not None) == 12
    # The forwarder pushes one message at a time: Eastgate stays well inside what it can take.
    per_second = sum(1 / d["everySeconds"] for d in eastgate if not d.get("quiet"))
    assert per_second < 10
    names = {s["name"] for s in config["scenarios"]}
    assert {
        "probe-silent",
        "gateway-silent",
        "room-warming",
        "defrost-off-schedule",
        "door-flood",
    } <= names
    assert any(
        s["name"] == "gateway-silent" and (s["everyMinutes"], s["durationMinutes"]) == (60, 20)
        for s in config["scenarios"]
    )
    assert by_id["eastgate-f1-rs-07"]["fixed"] == {"door.open": False, "air.temperature": -200.0}
    assert all(d.get("siteId") for d in eastgate)
