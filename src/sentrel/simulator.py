"""MQTT simulator: one client per gateway, one uplink per device per tick.

The config file (written by ``sentrel seed --simulator-config``) holds each gateway's broker
password, so it lives under the git-ignored ``var/``.

Values are a gentle random walk per channel: a number stays within 0.3 of a per-key base, a
boolean flips with probability 0.02, an integer moves by 1, a string is fixed. ``coldroom_v1``
devices send its six-byte binary frame; every other device sends the single-sample JSON
``{"readings": {...}}``. Physical gateways add ``rssi`` and ``snr`` user properties, as a radio
gateway would. Value generation and payload building are pure, given a seeded ``Random``.

Each gateway client also listens on its own downlink filter. A commanded ``set_setpoint`` is
held (not random-walked) from then on; ``start_defrost`` makes ``defrost.active`` true for the
next uplink only. Anything else, or anything malformed, is logged and ignored.

A ``passthrough`` device with ``snapshotEvery: N`` (and a ``deviceId``, which the seed writes)
also announces a snapshot every N ticks: it mints an upload through the API with the service
key, uploads a tiny PNG, then publishes a ``snapshot`` event on its uplink topic. Without a
service key the snapshots are skipped, with one log line.

Scenario runs (``sentrel.scenarios``) come from the config's ``scenarios`` schedule and from the
control endpoint served in this process. Each tick applies their ``Effects`` to what is
published, after the walk: a silent gateway publishes nothing (silence wins), a warmed zone's
``air.temperature`` is the walk's value plus the delta, a held door reads ``true``. The walk
state keeps the unwarmed values, so readings return to the walk when a run ends.
"""

import asyncio
import base64
import contextlib
import json
import logging
import random
import time
import zlib
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import aiomqtt
import httpx
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from pydantic import Field

from sentrel.broker.topics import downlink_filter, parse_downlink_topic, uplink_topic
from sentrel.brokerurl import client_kwargs
from sentrel.catalogue.spec import DataType
from sentrel.scenarios import (
    DOOR_KEY,
    FLOOD_STEP_S,
    NO_EFFECTS,
    TEMPERATURE_KEY,
    ControlEndpoint,
    Effects,
    ScenarioBook,
    ScheduledScenario,
    control_server,
    effects,
)
from sentrel.schemas import CamelModel
from sentrel.telemetry.decoders import encode_coldroom_v1

logger = logging.getLogger("sentrel.simulator")

Value = bool | int | float | str

NUMBER_SPREAD = 0.3
NUMBER_STEP = 0.1
FLIP_PROBABILITY = 0.02
FIXED_STRING = "sim-1.0"
EXCURSION_TEMPERATURE = 12.0  # deg C; above the seeded room sensor's temp_high (8)
# Per-key bases for the demo channels; any other number key gets one derived from its name.
NUMBER_BASES: Mapping[str, float] = {
    "air.temperature": 3.5,
    "air.humidity": 62.0,
    "control.setpoint": -20.0,
    "evaporator.temperature": -24.0,
}


# A valid 1x1 PNG: the simulator needs no image library.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
)
PNG_TYPE = "image/png"
HTTP_TIMEOUT_S = 10
# Each gateway's first broker connection is retried after each delay in turn (the last one
# repeats) until the next wait would pass that gateway's budget: the broker may still be
# starting, or not yet able to reach the API that authenticates its clients. A link lost after
# that is not retried.
CONNECT_DELAYS_S = (1, 2, 4, 8, 10)
CONNECT_BUDGET_S = 120

SETPOINT_KEY = "control.setpoint"
DEFROST_KEY = "defrost.active"
# Control flags kept in a device's state beside its readings (never published as readings):
# a held channel is not random-walked; a one-shot channel reads False again after one uplink.
HOLD_PREFIX = "hold:"
ONESHOT_PREFIX = "oneshot:"
# A channel true until an epoch second (a defrost lasts its minutes).
UNTIL_PREFIX = "until:"
DEFROST_MINUTES = 30
MAX_DEFROST_MINUTES = 240

# Eastgate's meters: power follows a compressor that runs 12 minutes in 20, and the energy
# total is a closed-form function of time, so it only grows and the backfill meets it exactly.
POWER_KEY = "power"
RUNNING_KEY = "compressor.running"
ENERGY_KEY = "energy.total"
RUNNING_W = 2400.0
IDLE_W = 150.0
DUTY_MINUTES = (12, 20)
ENERGY_ANCHOR = datetime(2025, 1, 1, tzinfo=UTC)


class SimChannel(CamelModel):
    key: str
    data_type: DataType


class SimDevice(CamelModel):
    external_id: str
    decoder: str
    channels: list[SimChannel]
    device_id: UUID | None = None  # the API's id, needed to mint a snapshot upload
    snapshot_every: int | None = Field(default=None, ge=1)  # ticks between snapshots
    zone_id: UUID | None = None  # the zone a room-warming run targets
    # Seconds between uplinks; without one the device publishes every tick.
    every_seconds: int | None = Field(default=None, ge=1)
    # Reports nothing by design (a camera): never publishes.
    quiet: bool = False
    # Readings published as they are, whatever the walk does (a probe reading nonsense).
    fixed: dict[str, bool | int | float | str] = {}
    site_id: UUID | None = None  # the site a door-flood run targets
    flood_order: int | None = Field(default=None, ge=0)  # this door's place in a flood


class SimGateway(CamelModel):
    gateway_id: UUID
    kind: Literal["physical", "self_reporting"]
    password: str
    devices: list[SimDevice]


class SimulatorConfig(CamelModel):
    broker_url: str
    gateways: list[SimGateway]
    scenarios: list[ScheduledScenario] = []

    @classmethod
    def load(cls, path: Path) -> "SimulatorConfig":
        return cls.model_validate_json(path.read_text(encoding="utf-8"))


def _crc(text: str) -> int:
    return zlib.crc32(text.encode("utf-8"))


def publishes(device: SimDevice, tick: int, interval_s: float, fx: Effects) -> bool:
    """Whether the device sends an uplink on this tick: never when quiet or silenced; else once
    every ``every_seconds``, its phase taken from its external id so a fleet spreads out."""
    if device.quiet or device.external_id in fx.silent_devices:
        return False
    if device.every_seconds is None:
        return True
    every = max(1, round(device.every_seconds / interval_s))
    return (tick + _crc(device.external_id) % every) % every == 0


def compressor_running(external_id: str, at: datetime) -> bool:
    """A compressor runs 12 minutes in every 20, each meter at its own phase."""
    on, period = DUTY_MINUTES
    minute = int(at.timestamp() // 60)
    return (minute + _crc(external_id) % period) % period < on


def mean_load_kw(external_id: str) -> float:
    """A meter's own mean load, 0.6 to 1.4 kW."""
    return 0.6 + (_crc(external_id) % 100) / 100 * 0.8


def load_scale(external_id: str) -> float:
    """How a meter's compressor compares with the reference duty's mean (12 minutes in 20 at
    2.4 kW, the rest at 150 W: 1.5 kW), so its power averages what its energy grows by."""
    on, period = DUTY_MINUTES
    reference_kw = (on * RUNNING_W + (period - on) * IDLE_W) / period / 1000
    return mean_load_kw(external_id) / reference_kw


def energy_at(external_id: str, at: datetime) -> float:
    """A meter's running total in kWh at ``at``: its mean load times the hours since the anchor.
    Live readings and the backfill both read it, so they agree."""
    return mean_load_kw(external_id) * max(0.0, (at - ENERGY_ANCHOR).total_seconds()) / 3600


def number_base(key: str) -> float:
    """The value a number channel wanders around: known keys have one, others hash to 0..40."""
    if key in NUMBER_BASES:
        return NUMBER_BASES[key]
    return float(zlib.crc32(key.encode("utf-8")) % 41)


def generate_value(
    data_type: DataType, key: str, previous: object | None, rng: random.Random
) -> Value:
    """The channel's next value after ``previous`` (``None`` on the first tick)."""
    if data_type == "number":
        base = number_base(key)
        start = previous if isinstance(previous, float) else base
        step = start + rng.uniform(-NUMBER_STEP, NUMBER_STEP)
        return round(min(base + NUMBER_SPREAD, max(base - NUMBER_SPREAD, step)), 2)
    if data_type == "boolean":
        current = previous if isinstance(previous, bool) else False
        return not current if rng.random() < FLIP_PROBABILITY else current
    if data_type == "integer":
        count = previous if type(previous) is int else 0
        return count + rng.choice((-1, 1))
    return FIXED_STRING


def device_readings(
    device: SimDevice,
    previous: Mapping[str, object],
    rng: random.Random,
    *,
    excursion: bool = False,
    now: datetime | None = None,
) -> dict[str, Value]:
    """One value per channel of the device, each continuing from ``previous``.

    A fixed reading is published as it is; ``power`` follows the compressor and
    ``energy.total`` is the meter's running total at ``now``; a channel set until a time reads
    true until then. With ``excursion``, ``air.temperature`` (if the device has it) is
    ``EXCURSION_TEMPERATURE``.
    """
    at = now if now is not None else datetime.now(UTC)
    readings: dict[str, Value] = {}
    for c in device.channels:
        held = previous.get(c.key)
        until = previous.get(UNTIL_PREFIX + c.key)
        if c.key in device.fixed:
            readings[c.key] = device.fixed[c.key]
        elif c.key == POWER_KEY and c.data_type == "number":
            running = compressor_running(device.external_id, at)
            spread = 50.0 if running else 10.0
            base = (RUNNING_W if running else IDLE_W) * load_scale(device.external_id)
            readings[c.key] = round(base + rng.uniform(-spread, spread), 1)
        elif c.key == RUNNING_KEY and c.data_type == "boolean":
            readings[c.key] = compressor_running(device.external_id, at)
        elif c.key == ENERGY_KEY and c.data_type == "number":
            readings[c.key] = round(energy_at(device.external_id, at), 2)
        elif isinstance(until, int | float) and not isinstance(until, bool):
            readings[c.key] = at.timestamp() < until
        elif c.key == DEFROST_KEY and c.data_type == "boolean":
            readings[c.key] = False  # no defrost unless a command (or an incident) starts one
        elif previous.get(HOLD_PREFIX + c.key) is True and isinstance(
            held, bool | int | float | str
        ):
            readings[c.key] = held
        else:
            readings[c.key] = generate_value(c.data_type, c.key, held, rng)
    if excursion and "air.temperature" in readings:
        readings["air.temperature"] = EXCURSION_TEMPERATURE
    return readings


def apply_command(
    device: SimDevice, state: dict[str, Value], payload: bytes, now: datetime | None = None
) -> bool:
    """Apply a downlink command to the device's ``state``; ``False`` if it was ignored.

    ``start_defrost`` holds ``defrost.active`` true for ``params.minutes`` (30 by default)."""
    try:
        command = json.loads(payload)
    except (ValueError, RecursionError):
        logger.warning("ignoring a downlink that is not JSON")
        return False
    name = command.get("name") if isinstance(command, dict) else None
    channels = {c.key for c in device.channels}
    if name == "set_setpoint" and SETPOINT_KEY in channels:
        params = command.get("params")
        value = params.get("value") if isinstance(params, dict) else None
        if isinstance(value, bool) or not isinstance(value, int | float):
            logger.warning("ignoring set_setpoint without a numeric value")
            return False
        state[SETPOINT_KEY] = float(value)
        state[HOLD_PREFIX + SETPOINT_KEY] = True
        return True
    if name == "start_defrost" and DEFROST_KEY in channels:
        params = command.get("params")
        minutes = params.get("minutes") if isinstance(params, dict) else None
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int)
            or not (1 <= minutes <= MAX_DEFROST_MINUTES)
        ):
            minutes = DEFROST_MINUTES
        at = now if now is not None else datetime.now(UTC)
        state[DEFROST_KEY] = True
        state[UNTIL_PREFIX + DEFROST_KEY] = at.timestamp() + minutes * 60
        return True
    logger.warning("ignoring unsupported downlink command %r", name)
    return False


def _next_state(previous: Mapping[str, Value], readings: dict[str, Value]) -> dict[str, Value]:
    """The state after an uplink: the readings, the holds kept, the one-shots spent."""
    state = dict(readings)
    for key, flag in previous.items():
        if key.startswith((HOLD_PREFIX, UNTIL_PREFIX)):
            state[key] = flag
        elif key.startswith(ONESHOT_PREFIX):
            state[key.removeprefix(ONESHOT_PREFIX)] = False
    return state


def apply_effects(
    device: SimDevice, readings: Mapping[str, Value], fx: Effects
) -> dict[str, Value]:
    """What the device publishes this tick: ``readings`` with the scenarios' effects on top."""
    published = dict(readings)
    delta = fx.warm_zones.get(str(device.zone_id)) if device.zone_id is not None else None
    temperature = published.get(TEMPERATURE_KEY)
    if delta and isinstance(temperature, int | float) and not isinstance(temperature, bool):
        published[TEMPERATURE_KEY] = round(temperature + delta, 2)
    if device.external_id in fx.held_doors and DOOR_KEY in published:
        published[DOOR_KEY] = True
    if device.external_id in fx.defrosting and DEFROST_KEY in published:
        published[DEFROST_KEY] = True
    flood = fx.floods.get(str(device.site_id)) if device.site_id is not None else None
    if (
        flood is not None
        and device.flood_order is not None
        and DOOR_KEY in published
        and flood >= device.flood_order * FLOOD_STEP_S
    ):
        published[DOOR_KEY] = True
    return published


def build_payload(device: SimDevice, readings: Mapping[str, Value]) -> bytes:
    """The device's uplink payload: ``coldroom_v1`` binary, else single-sample JSON."""
    if device.decoder == "coldroom_v1":
        temperature = readings.get("air.temperature")
        humidity = readings.get("air.humidity", 0.0)
        return encode_coldroom_v1(
            temperature=float(temperature) if temperature is not None else None,
            humidity=float(humidity),
            door_open=bool(readings.get("door.open", False)),
        )
    return json.dumps({"readings": dict(readings)}).encode("utf-8")


def radio_properties(rng: random.Random) -> dict[str, str]:
    """What a radio gateway reports with each uplink: rssi -110..-60 dBm, snr -5..12 dB."""
    return {"rssi": str(rng.randint(-110, -60)), "snr": str(round(rng.uniform(-5, 12), 1))}


def _publish_properties(radio: Mapping[str, str]) -> Properties:
    properties = Properties(PacketTypes.PUBLISH)  # type: ignore[no-untyped-call]
    properties.UserProperty = list(radio.items())
    return properties


def snapshots_enabled(device: SimDevice) -> bool:
    """Events travel as JSON, so only a ``passthrough`` device can announce a snapshot."""
    return device.decoder == "passthrough"


async def snapshot_event(
    http: httpx.AsyncClient, service_key: str, device_id: UUID, now: datetime
) -> dict[str, object] | None:
    """Mint an upload, upload ``TINY_PNG`` as the target says, and return the ``snapshot`` event
    that announces it (``None`` after a logged failure). ``http`` is bound to the API."""
    try:
        minted = await http.post(
            f"/api/v1/devices/{device_id}/uploads",
            json={"contentType": PNG_TYPE, "size": len(TINY_PNG)},
            headers={"Authorization": f"Bearer {service_key}"},
        )
        minted.raise_for_status()
        doc = minted.json()
        target = doc["upload"]
        if target["method"] == "POST":  # form fields first, the file last
            sent = await http.post(
                target["url"], data=target["fields"], files={"file": ("snap.png", TINY_PNG)}
            )
        else:
            sent = await http.put(target["url"], headers=target["headers"], content=TINY_PNG)
        sent.raise_for_status()
        key = doc["key"]
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as exc:
        logger.warning("snapshot for %s skipped: %s", device_id, type(exc).__name__)
        return None
    return {
        "type": "snapshot",
        "ts": now.isoformat(),
        "body": {"key": key, "contentType": PNG_TYPE, "size": len(TINY_PNG)},
    }


async def _tick(
    clients: Mapping[UUID, aiomqtt.Client],
    config: SimulatorConfig,
    state: dict[tuple[UUID, str], dict[str, Value]],
    rng: random.Random,
    excursion: str | None = None,
    *,
    tick: int = 1,
    api: httpx.AsyncClient | None = None,
    service_key: str | None = None,
    effects: Effects | None = None,
    interval_s: float = 60.0,
) -> int:
    fx = effects if effects is not None else NO_EFFECTS
    sent = 0
    for gateway in config.gateways:
        if str(gateway.gateway_id) in fx.silent_gateways:
            continue  # silence wins: nothing from the gateway or its devices
        client = clients[gateway.gateway_id]
        for device in gateway.devices:
            if not publishes(device, tick, interval_s, fx):
                continue
            key = (gateway.gateway_id, device.external_id)
            previous = state.get(key, {})
            readings = device_readings(
                device, previous, rng, excursion=device.external_id == excursion
            )
            state[key] = _next_state(previous, readings)  # the walk, before any scenario
            properties = (
                _publish_properties(radio_properties(rng)) if gateway.kind == "physical" else None
            )
            await client.publish(
                uplink_topic(gateway.gateway_id, device.external_id),
                build_payload(device, apply_effects(device, readings, fx)),
                qos=1,
                properties=properties,
            )
            sent += 1
            if (
                api is not None
                and service_key is not None
                and snapshots_enabled(device)
                and device.snapshot_every is not None
                and device.device_id is not None
                and tick % device.snapshot_every == 0
            ):
                event = await snapshot_event(api, service_key, device.device_id, datetime.now(UTC))
                if event is not None:
                    await client.publish(
                        uplink_topic(gateway.gateway_id, device.external_id),
                        json.dumps({"events": [event]}).encode("utf-8"),
                        qos=1,
                        properties=properties,
                    )
                    sent += 1
    return sent


async def _listen(
    gateway: SimGateway, client: aiomqtt.Client, state: dict[tuple[UUID, str], dict[str, Value]]
) -> None:
    """Apply each command that arrives on the gateway's downlink to the addressed device."""
    devices = {d.external_id: d for d in gateway.devices}
    async for message in client.messages:
        parsed = parse_downlink_topic(str(message.topic))
        device = devices.get(parsed[1]) if parsed is not None else None
        if parsed is None or parsed[0] != gateway.gateway_id or device is None:
            logger.warning("ignoring a downlink on %s", message.topic)
            continue
        payload = message.payload
        if isinstance(payload, bytes | bytearray):
            apply_command(
                device,
                state.setdefault((gateway.gateway_id, device.external_id), {}),
                bytes(payload),
            )


async def run(
    config: SimulatorConfig,
    *,
    interval_s: float = 5,
    once: bool = False,
    seed: int | None = None,
    excursion: str | None = None,
    api_url: str | None = None,
    service_key: str | None = None,
    book: ScenarioBook | None = None,
    control: ControlEndpoint | None = None,
    retry: bool = True,
    client_factory: Callable[..., aiomqtt.Client] = aiomqtt.Client,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Connect every gateway, then publish a tick every ``interval_s`` (one tick with ``once``).

    ``excursion`` names a device (external id) whose ``air.temperature`` reads 12.0 throughout.
    ``api_url`` and ``service_key`` (``blobs:write``) let devices with ``snapshot_every``
    announce snapshots; without a key they are skipped, logged once.

    ``book`` holds the scenario runs (a new one from ``config`` if not given); each tick starts
    the scheduled runs that are due. With ``control``, the control endpoint is served on its
    socket for as long as the simulator runs.

    A refused first connection is retried (``CONNECT_DELAYS_S``, within ``CONNECT_BUDGET_S`` per
    gateway), logging each retry, unless ``retry`` is false; then, or once a gateway's budget is
    spent, it raises ``aiomqtt.MqttError``, as a lost link does. ``client_factory``, ``sleep``
    and ``clock`` are for tests.
    """
    broker = client_kwargs(config.broker_url)
    rng = random.Random(seed)
    state: dict[tuple[UUID, str], dict[str, Value]] = {}
    book = book if book is not None else ScenarioBook(config)
    if config.scenarios and interval_s > 60:
        logger.warning(
            "the scenario schedule needs a tick every minute; at a %g s interval some "
            "scheduled runs will not start",
            interval_s,
        )
    async with AsyncExitStack() as stack:
        background: list[asyncio.Task[None]] = []
        if control is not None:
            server = control_server(book, control.token)
            serving = asyncio.create_task(server.serve(sockets=[control.sock]))
            background.append(serving)

            async def stop_serving() -> None:
                server.should_exit = True
                with contextlib.suppress(Exception):
                    await serving

            stack.push_async_callback(stop_serving)
        api: httpx.AsyncClient | None = None
        wanting = [d for g in config.gateways for d in g.devices if d.snapshot_every]
        for device in wanting:
            if not snapshots_enabled(device):
                logger.warning(
                    "snapshots skipped for %s: its %s decoder cannot carry events",
                    device.external_id,
                    device.decoder,
                )
        if any(snapshots_enabled(d) for d in wanting):
            if service_key is None or api_url is None:
                logger.warning("snapshots skipped: no --api-url and --service-key given")
            else:
                api = await stack.enter_async_context(
                    httpx.AsyncClient(base_url=api_url, timeout=HTTP_TIMEOUT_S)
                )
        clients: dict[UUID, aiomqtt.Client] = {}
        for gateway in config.gateways:
            username = str(gateway.gateway_id)
            first_try, retries = clock(), 0  # per gateway: one bad gateway cannot starve the rest
            while gateway.gateway_id not in clients:
                client = client_factory(
                    **broker,
                    identifier=username,  # the broker requires client id == username
                    username=username,
                    password=gateway.password,
                    protocol=aiomqtt.ProtocolVersion.V5,
                )
                try:
                    clients[gateway.gateway_id] = await stack.enter_async_context(client)
                except aiomqtt.MqttError as exc:
                    delay = CONNECT_DELAYS_S[min(retries, len(CONNECT_DELAYS_S) - 1)]
                    if not retry or clock() - first_try + delay > CONNECT_BUDGET_S:
                        raise
                    retries += 1
                    logger.warning(
                        "broker connection failed (%s); retry %d in %g s", exc, retries, delay
                    )
                    await sleep(delay)
        listeners: list[asyncio.Task[None]] = []
        for gateway in config.gateways:
            client = clients[gateway.gateway_id]
            granted = await client.subscribe(downlink_filter(gateway.gateway_id), qos=1)
            if any((code if isinstance(code, int) else code.value) >= 0x80 for code in granted):
                raise aiomqtt.MqttError(f"downlink subscription refused for {gateway.gateway_id}")
            listeners.append(asyncio.create_task(_listen(gateway, client, state)))
        stack.callback(lambda: [task.cancel() for task in listeners])
        tick = 0
        while True:
            tick += 1
            for task in listeners + background:
                if task.done():
                    task.result()  # a lost link, or a failed control endpoint, raises here
            now = datetime.now(UTC)
            for started in book.start_due(now):
                logger.info(
                    "scenario %s on %s started until %s (scheduled)",
                    started.name,
                    started.target,
                    started.ends_at,
                )
            sent = await _tick(
                clients,
                config,
                state,
                rng,
                excursion,
                tick=tick,
                api=api,
                service_key=service_key,
                effects=effects(book.active(now), now, tick_s=interval_s),
                interval_s=interval_s,
            )
            logger.info("published %d uplinks from %d gateways", sent, len(clients))
            if once:
                return
            await asyncio.sleep(interval_s)
