"""Scenario mode for the MQTT simulator: incidents on a schedule and on demand.

A run is ``(name, target, started_at, ends_at)``. These scenarios exist:

- ``room-warming`` (target: a zone id): ``air.temperature`` of the zone's devices reads its walk
  plus 1.0 C per whole minute since the start, capped at +8 C;
- ``door-left-open`` (target: a device external id): ``door.open`` reads ``true``;
- ``gateway-silent`` (target: a gateway id): the gateway publishes nothing. Silence wins over
  every other effect on that gateway's devices.
- ``probe-silent`` (target: a device external id): that one device publishes nothing;
- ``defrost-off-schedule`` (target: a controller's external id): ``defrost.active`` reads true;
- ``door-flood`` (target: a site id): the site's doors with a ``floodOrder`` open one after
  another, ``FLOOD_STEP_S`` apart, so twelve open inside five minutes.

``effects`` turns the active runs into what one tick does; the simulator applies it to what it
publishes and never to its walk state, so readings return to the walk when a run ends.

Runs come from the config's schedule (``ScenarioBook.start_due``, once a tick) and from the
control endpoint ``control_app`` serves inside the simulator process: ``POST /scenarios`` and
``GET /scenarios``, behind a bearer token when one is set (required off loopback).
"""

import contextlib
import ipaddress
import json
import logging
import math
import secrets
import socket
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, get_args
from uuid import UUID

import uvicorn
from pydantic import ConfigDict, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from sentrel.schemas import CamelModel

if TYPE_CHECKING:
    from sentrel.simulator import SimulatorConfig

logger = logging.getLogger("sentrel.simulator")

ScenarioName = Literal[
    "room-warming",
    "door-left-open",
    "gateway-silent",
    "probe-silent",
    "defrost-off-schedule",
    "door-flood",
]
NAMES: tuple[ScenarioName, ...] = get_args(ScenarioName)

WARM_STEP_C = 1.0  # per minute
WARM_CAP_C = 8.0
MIN_RUN_MINUTES = 1
MAX_RUN_MINUTES = 240
TEMPERATURE_KEY = "air.temperature"
DOOR_KEY = "door.open"
DEFROST_KEY = "defrost.active"
FLOOD_STEP_S = 25.0
DEFAULT_TICK_S = 60.0
DEFAULT_CONTROL_HOST = "127.0.0.1"
DEFAULT_CONTROL_PORT = 8765
MAX_BODY_BYTES = 4096


class ScenarioError(ValueError):
    """A run that cannot start: unknown name, a target the config lacks, or bad minutes."""


class ScenarioRun(CamelModel):
    model_config = ConfigDict(frozen=True)

    name: ScenarioName
    target: str
    started_at: datetime
    ends_at: datetime

    def active_at(self, now: datetime) -> bool:
        return self.started_at <= now < self.ends_at


class ScheduledScenario(CamelModel):
    """A run of ``duration_minutes`` starting each minute where
    ``(minutes since midnight UTC - offset_minutes) % every_minutes == 0``."""

    name: ScenarioName
    target: str
    every_minutes: int = Field(ge=1)
    duration_minutes: int = Field(ge=MIN_RUN_MINUTES, le=MAX_RUN_MINUTES)
    offset_minutes: int = Field(default=0, ge=0)

    def due(self, now: datetime) -> bool:
        now = now.astimezone(UTC)
        minute = now.hour * 60 + now.minute
        return (minute - self.offset_minutes) % self.every_minutes == 0


@dataclass(frozen=True)
class Effects:
    warm_zones: dict[str, float]  # zone id -> degrees C added to air.temperature
    held_doors: set[str]  # device external ids whose door.open reads true
    silent_gateways: set[str]  # gateway ids that publish nothing
    silent_devices: frozenset[str] = frozenset()  # device external ids that publish nothing
    defrosting: frozenset[str] = frozenset()  # controller external ids reading defrost.active
    floods: Mapping[str, float] = field(default_factory=dict)  # site id -> seconds since start


NO_EFFECTS = Effects(warm_zones={}, held_doors=set(), silent_gateways=set())


def warming(elapsed_s: float, tick_s: float = DEFAULT_TICK_S) -> float:
    """Degrees added after ``elapsed_s``: whole ticks of ``tick_s``, 1.0 C per minute of them,
    capped at ``WARM_CAP_C``. A 60 s tick warms 1 C a tick; a 5 s tick 1/12 C a tick."""
    ticks = math.floor(max(elapsed_s, 0.0) / tick_s)
    return round(min(WARM_STEP_C * ticks * tick_s / 60, WARM_CAP_C), 4)


def effects(runs: Iterable[ScenarioRun], now: datetime, tick_s: float = DEFAULT_TICK_S) -> Effects:
    """What the runs active at ``now`` do to one tick. Overlapping warmings of a zone take the
    larger delta."""
    warm: dict[str, float] = {}
    doors: set[str] = set()
    silent: set[str] = set()
    quiet: set[str] = set()
    defrosting: set[str] = set()
    floods: dict[str, float] = {}
    for run in runs:
        if not run.active_at(now):
            continue
        elapsed = (now - run.started_at).total_seconds()
        if run.name == "room-warming":
            delta = warming(elapsed, tick_s)
            warm[run.target] = max(delta, warm.get(run.target, 0.0))
        elif run.name == "door-left-open":
            doors.add(run.target)
        elif run.name == "gateway-silent":
            silent.add(run.target)
        elif run.name == "probe-silent":
            quiet.add(run.target)
        elif run.name == "defrost-off-schedule":
            defrosting.add(run.target)
        else:
            floods[run.target] = max(elapsed, floods.get(run.target, 0.0))
    return Effects(
        warm_zones=warm,
        held_doors=doors,
        silent_gateways=silent,
        silent_devices=frozenset(quiet),
        defrosting=frozenset(defrosting),
        floods=floods,
    )


def _uuid_target(target: str, kind: str, known: set[UUID]) -> str:
    try:
        parsed = UUID(target)
    except ValueError:
        raise ScenarioError(f"{target} is not a {kind} id") from None
    if parsed not in known:
        raise ScenarioError(f"no simulated {kind} {target}")
    return str(parsed)


def check_target(config: "SimulatorConfig", name: str, target: str) -> str:
    """``target`` in canonical form if the config has a target of the kind ``name`` takes."""
    devices = [d for g in config.gateways for d in g.devices]
    if name == "room-warming":
        zones = {d.zone_id for d in devices if d.zone_id is not None}
        return _uuid_target(target, "zone", zones)
    if name == "door-left-open":
        if not any(
            d.external_id == target and any(c.key == DOOR_KEY for c in d.channels) for d in devices
        ):
            raise ScenarioError(f"no simulated door device {target}")
        return target
    if name == "gateway-silent":
        return _uuid_target(target, "gateway", {g.gateway_id for g in config.gateways})
    if name == "probe-silent":
        if not any(d.external_id == target for d in devices):
            raise ScenarioError(f"no simulated device {target}")
        return target
    if name == "defrost-off-schedule":
        if not any(
            d.external_id == target and any(c.key == DEFROST_KEY for c in d.channels)
            for d in devices
        ):
            raise ScenarioError(f"no simulated controller {target}")
        return target
    if name == "door-flood":
        sites = {d.site_id for d in devices if d.site_id is not None and d.flood_order is not None}
        return _uuid_target(target, "site with flood doors", sites)
    raise ScenarioError(f"unknown scenario {name}; use one of {', '.join(NAMES)}")


class ScenarioBook:
    """The runs of one simulator process, in memory. Not thread-safe: the publish loop and the
    control endpoint share one event loop."""

    def __init__(self, config: "SimulatorConfig") -> None:
        self._config = config
        self._runs: list[ScenarioRun] = []
        self._schedule = [(s, check_target(config, s.name, s.target)) for s in config.scenarios]

    def start(self, name: str, target: str, minutes: int, now: datetime) -> ScenarioRun:
        canonical = check_target(self._config, name, target)
        if not MIN_RUN_MINUTES <= minutes <= MAX_RUN_MINUTES:
            raise ScenarioError(f"minutes must be {MIN_RUN_MINUTES} to {MAX_RUN_MINUTES}")
        if any(r.name == name and r.target == canonical for r in self.active(now)):
            raise ScenarioError(f"{name} is already running on {canonical}")
        run = ScenarioRun(
            name=name,  # check_target accepted it
            target=canonical,
            started_at=now,
            ends_at=now + timedelta(minutes=minutes),
        )
        self._runs.append(run)
        return run

    def active(self, now: datetime) -> list[ScenarioRun]:
        """The runs active at ``now``; ended runs are dropped from the book."""
        self._runs = [r for r in self._runs if r.ends_at > now]
        return [r for r in self._runs if r.active_at(now)]

    def start_due(self, now: datetime) -> list[ScenarioRun]:
        """Start each scheduled run due at ``now`` that is not already active."""
        running = {(r.name, r.target) for r in self.active(now)}
        started: list[ScenarioRun] = []
        for scheduled, target in self._schedule:
            if scheduled.due(now) and (scheduled.name, target) not in running:
                run = self.start(scheduled.name, target, scheduled.duration_minutes, now)
                running.add((run.name, run.target))
                started.append(run)
        return started


# --- the control endpoint ----------------------------------------------------------------------


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bind_control(host: str, port: int) -> socket.socket:
    """A listening socket for the control endpoint (``OSError`` if it cannot bind)."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen()
    except OSError:
        sock.close()
        raise
    sock.setblocking(False)
    return sock


def _host_name(host_header: str) -> str:
    """The name or address in a ``Host`` header, without its port or IPv6 brackets."""
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[1:].partition("]")[0]
    return host.partition(":")[0]


@dataclass(frozen=True)
class ControlEndpoint:
    """Where the control endpoint is served. A socket bound off loopback needs a token."""

    sock: socket.socket  # from bind_control
    token: str | None

    def __post_init__(self) -> None:
        host = str(self.sock.getsockname()[0])
        if not self.token and not is_loopback(host):
            raise ScenarioError(f"a control token is required to serve on {host}")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _run_json(run: ScenarioRun) -> dict[str, object]:
    return run.model_dump(mode="json", by_alias=True)


def control_app(book: ScenarioBook, token: str | None) -> Starlette:
    """``POST /scenarios {name, target, minutes}`` -> ``201 {run}``; ``GET /scenarios`` ->
    ``{runs}``, the active ones. A bad body is ``422``; with ``token``, a request without
    ``Authorization: Bearer <token>`` is ``401``. Without one, a request whose ``Host`` is not a
    loopback name or address is ``403``: a DNS-rebinding page reaches 127.0.0.1 under its own
    name, so the browser sends that name."""
    expected = f"Bearer {token}".encode() if token is not None else None

    def refusal(request: Request) -> JSONResponse | None:
        if expected is None:
            if is_loopback(_host_name(request.headers.get("host", ""))):
                return None
            return _error(403, "host_not_allowed", "without a token only loopback is served")
        given = request.headers.get("authorization", "").encode()
        if secrets.compare_digest(given, expected):
            return None
        return _error(401, "unauthenticated", "Authentication required")

    async def list_runs(request: Request) -> JSONResponse:
        if (refused := refusal(request)) is not None:
            return refused
        return JSONResponse({"runs": [_run_json(r) for r in book.active(datetime.now(UTC))]})

    async def start_run(request: Request) -> JSONResponse:
        if (refused := refusal(request)) is not None:
            return refused
        # Only JSON is read: a cross-site form or no-cors fetch cannot send it unpreflighted.
        media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media_type != "application/json":
            return _error(415, "unsupported_media_type", "the body must be application/json")
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY_BYTES:
                return _error(413, "body_too_large", f"the body is over {MAX_BODY_BYTES} bytes")
        try:
            body = json.loads(raw)
        except ValueError:
            return _error(422, "invalid_scenario", "the body is not JSON")
        name = body.get("name") if isinstance(body, dict) else None
        target = body.get("target") if isinstance(body, dict) else None
        minutes = body.get("minutes") if isinstance(body, dict) else None
        if not isinstance(name, str) or not isinstance(target, str) or type(minutes) is not int:
            return _error(
                422, "invalid_scenario", "the body is {name: string, target: string, minutes: int}"
            )
        try:
            run = book.start(name, target, minutes, datetime.now(UTC))
        except ScenarioError as exc:
            return _error(422, "invalid_scenario", str(exc))
        logger.info("scenario %s on %s started until %s", run.name, run.target, run.ends_at)
        return JSONResponse({"run": _run_json(run)}, status_code=201)

    return Starlette(
        routes=[
            Route("/scenarios", list_runs, methods=["GET"]),
            Route("/scenarios", start_run, methods=["POST"]),
        ]
    )


class _ControlServer(uvicorn.Server):
    """Leaves the process's signal handlers to the simulator's own loop."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def control_server(book: ScenarioBook, token: str | None) -> uvicorn.Server:
    """A server for ``control_app``; ``serve(sockets=[bind_control(...)])`` runs it."""
    return _ControlServer(
        uvicorn.Config(control_app(book, token), log_config=None, access_log=False, lifespan="off")
    )
