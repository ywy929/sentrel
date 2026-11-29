"""Scenario mode: effects of runs, the schedule, the book, the control endpoint, the tick, the
CLI and the seed's schedule. No broker here (see ``test_scenarios_e2e.py``)."""

import asyncio
import contextlib
import json
import logging
import random
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiomqtt
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from typer.testing import CliRunner as TyperRunner

from sentrel import simulator
from sentrel.cli import app as cli_app
from sentrel.db.session import system_session
from sentrel.scenarios import (
    NAMES,
    ControlEndpoint,
    Effects,
    ScenarioBook,
    ScenarioError,
    ScenarioRun,
    ScheduledScenario,
    bind_control,
    control_app,
    control_server,
    effects,
)
from sentrel.seed import simulator_config
from sentrel.simulator import SimChannel, SimDevice, SimGateway, SimulatorConfig, _tick
from sentrel.telemetry.decoders import DECODERS
from tests.conftest import CliRunner

T0 = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
ZONE = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
OTHER_ZONE = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
GATEWAY = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
ROOM_CHANNELS = [
    SimChannel(key="air.temperature", data_type="number"),
    SimChannel(key="air.humidity", data_type="number"),
    SimChannel(key="door.open", data_type="boolean"),
]
ROOM = SimDevice(external_id="rs-1", decoder="coldroom_v1", channels=ROOM_CHANNELS, zone_id=ZONE)
CONTROLLER = SimDevice(
    external_id="rc-1",
    decoder="passthrough",
    channels=[SimChannel(key="control.setpoint", data_type="number")],
    zone_id=OTHER_ZONE,
)
CONFIG = SimulatorConfig(
    broker_url="mqtt://localhost:1883",
    gateways=[
        SimGateway(gateway_id=GATEWAY, kind="physical", password="gk_x", devices=[ROOM, CONTROLLER])
    ],
)


def _run(name: str, target: str, start: datetime, minutes: int) -> ScenarioRun:
    return ScenarioRun(
        name=name,  # type: ignore[arg-type]
        target=target,
        started_at=start,
        ends_at=start + timedelta(minutes=minutes),
    )


# --- effects ------------------------------------------------------------------------------------


def test_effects_room_warming_ramps_and_caps() -> None:
    run = _run("room-warming", str(ZONE), T0, 30)
    at = {m: effects([run], T0 + timedelta(minutes=m)).warm_zones for m in (0, 1, 3, 8, 12, 29)}
    assert at[0] == {str(ZONE): 0.0}
    assert at[1] == {str(ZONE): 1.0}
    assert at[3] == {str(ZONE): 3.0}
    assert at[8] == {str(ZONE): 8.0}
    assert at[12] == {str(ZONE): 8.0}  # capped at +8
    assert at[29] == {str(ZONE): 8.0}
    # Part of a minute is not a whole tick at the default 60 s tick.
    assert effects([run], T0 + timedelta(seconds=119)).warm_zones == {str(ZONE): 1.0}
    # A 5 s tick still warms 1 C a minute, in twelfths.
    five = effects([run], T0 + timedelta(seconds=90), tick_s=5)
    assert five.warm_zones[str(ZONE)] == pytest.approx(1.5)
    assert effects([run], T0 + timedelta(minutes=4), tick_s=5).warm_zones == {str(ZONE): 4.0}
    # Nothing else is touched.
    fx = effects([run], T0 + timedelta(minutes=5))
    assert fx.held_doors == set() and fx.silent_gateways == set()


def test_effects_ended_run_has_no_effect() -> None:
    runs = [
        _run("room-warming", str(ZONE), T0, 15),
        _run("door-left-open", "rs-1", T0, 15),
        _run("gateway-silent", str(GATEWAY), T0, 15),
    ]
    during = effects(runs, T0 + timedelta(minutes=14, seconds=59))
    assert during == Effects(
        warm_zones={str(ZONE): 8.0}, held_doors={"rs-1"}, silent_gateways={str(GATEWAY)}
    )
    for now in (T0 + timedelta(minutes=15), T0 + timedelta(hours=3), T0 - timedelta(seconds=1)):
        assert effects(runs, now) == Effects(warm_zones={}, held_doors=set(), silent_gateways=set())


def test_effects_overlapping_warming_takes_the_larger() -> None:
    early = _run("room-warming", str(ZONE), T0, 60)
    late = _run("room-warming", str(ZONE), T0 + timedelta(minutes=4), 60)
    assert effects([late, early], T0 + timedelta(minutes=6)).warm_zones == {str(ZONE): 6.0}


# --- the tick ----------------------------------------------------------------------------------


class _Recorder:
    """Stands in for an ``aiomqtt.Client``: records each publish."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes]] = []

    async def publish(self, topic: str, payload: bytes, **_: object) -> None:
        self.sent.append((topic, payload))


def _room_sample(recorder: _Recorder) -> dict[str, object]:
    (payload,) = [p for t, p in recorder.sent if t.endswith("/rs-1")]
    (sample,) = DECODERS["coldroom_v1"].decode(payload, T0).samples
    return dict(sample.readings)


async def _one_tick(
    state: dict[tuple[uuid.UUID, str], dict[str, bool | int | float | str]],
    rng: random.Random,
    fx: Effects | None,
) -> _Recorder:
    recorder = _Recorder()
    await _tick({GATEWAY: recorder}, CONFIG, state, rng, effects=fx)  # type: ignore[dict-item]
    return recorder


async def test_tick_warmed_value_and_snap_back() -> None:
    rng = random.Random(11)
    state: dict[tuple[uuid.UUID, str], dict[str, bool | int | float | str]] = {}
    plain = _room_sample(await _one_tick(state, rng, None))
    assert float(plain["air.temperature"]) < 4  # type: ignore[arg-type]

    warm = Effects(warm_zones={str(ZONE): 5.0}, held_doors={"rs-1"}, silent_gateways=set())
    for _ in range(5):
        recorder = await _one_tick(state, rng, warm)
        sample = _room_sample(recorder)
        walked = state[(GATEWAY, "rs-1")]
        # Published: the walk plus the delta, the door held open.
        assert sample["air.temperature"] == pytest.approx(float(walked["air.temperature"]) + 5.0)
        assert float(sample["air.temperature"]) > 8  # type: ignore[arg-type]
        assert sample["door.open"] is True
        # Stored: the unwarmed walk, the door as the walk had it.
        assert float(walked["air.temperature"]) < 4
        assert walked["door.open"] is False  # this seed's walk never flips it
        # A device in another zone is not warmed.
        (other,) = [p for t, p in recorder.sent if t.endswith("/rc-1")]
        assert json.loads(other)["readings"]["control.setpoint"] < -19

    # The run ends: the very next reading is back on the walk.
    back = _room_sample(await _one_tick(state, rng, None))
    assert float(back["air.temperature"]) < 4  # type: ignore[arg-type]
    assert back["door.open"] == state[(GATEWAY, "rs-1")]["door.open"]


async def test_silence_wins_over_warming() -> None:
    rng = random.Random(2)
    state: dict[tuple[uuid.UUID, str], dict[str, bool | int | float | str]] = {}
    run = [
        _run("room-warming", str(ZONE), T0, 30),
        _run("door-left-open", "rs-1", T0, 30),
        _run("gateway-silent", str(GATEWAY), T0 + timedelta(minutes=2), 10),
    ]
    fx = effects(run, T0 + timedelta(minutes=5))
    assert fx.warm_zones and fx.held_doors and fx.silent_gateways
    assert (await _one_tick(state, rng, fx)).sent == []  # the gateway publishes nothing
    assert state == {}

    # Once the silence ends, the gateway's devices report again, warmed.
    fx = effects(run, T0 + timedelta(minutes=13))
    assert not fx.silent_gateways
    assert float(_room_sample(await _one_tick(state, rng, fx))["air.temperature"]) > 8  # type: ignore[arg-type]


# --- schedule and book -------------------------------------------------------------------------


def _config(*scheduled: ScheduledScenario) -> SimulatorConfig:
    return CONFIG.model_copy(update={"scenarios": list(scheduled)})


def test_schedule_starts_once_per_window() -> None:
    warming = ScheduledScenario(
        name="room-warming", target=str(ZONE), every_minutes=60, duration_minutes=15
    )
    door = ScheduledScenario(
        name="door-left-open",
        target="rs-1",
        every_minutes=45,
        duration_minutes=10,
        offset_minutes=20,
    )
    book = ScenarioBook(_config(warming, door))
    midnight = datetime(2026, 11, 22, tzinfo=UTC)

    started: list[ScenarioRun] = []
    now = midnight
    while now < midnight + timedelta(hours=2):  # a 5 s tick for two hours
        started += book.start_due(now)
        now += timedelta(seconds=5)
    starts = [(r.name, int((r.started_at - midnight).total_seconds() // 60)) for r in started]
    assert starts == [
        ("room-warming", 0),
        ("door-left-open", 20),
        ("room-warming", 60),
        ("door-left-open", 65),
        ("door-left-open", 110),
    ]
    (first,) = [r for r in started if r.name == "room-warming"][:1]
    assert first.ends_at - first.started_at == timedelta(minutes=15)

    # A run already active for (name, target), on demand say, holds the scheduled one back.
    book = ScenarioBook(_config(warming))
    book.start("room-warming", str(ZONE), 120, midnight - timedelta(minutes=30))
    assert book.start_due(midnight + timedelta(hours=1)) == []
    assert len(book.start_due(midnight + timedelta(hours=2))) == 1  # the on-demand run ended


def test_book_rejects_unknown_name_bad_target_bad_minutes() -> None:
    book = ScenarioBook(CONFIG)
    bad = [
        ("sauna", str(ZONE), 10, "unknown scenario"),
        ("room-warming", "not-a-uuid", 10, "zone"),
        ("room-warming", str(uuid.uuid4()), 10, "zone"),
        ("door-left-open", "nope", 10, "door"),
        ("door-left-open", "rc-1", 10, "door"),  # a device without door.open
        ("gateway-silent", str(ZONE), 10, "gateway"),
        ("gateway-silent", "gw", 10, "gateway"),
        ("room-warming", str(ZONE), 0, "minutes"),
        ("room-warming", str(ZONE), 241, "minutes"),
    ]
    for name, target, minutes, needle in bad:
        with pytest.raises(ScenarioError, match=needle):
            book.start(name, target, minutes, T0)
    assert book.active(T0) == []

    # The upper bound is allowed; a target in other case is the same zone or gateway.
    run = book.start("room-warming", str(ZONE).upper(), 240, T0)
    assert run.target == str(ZONE)
    assert run.ends_at == T0 + timedelta(hours=4)
    # One active run per (name, target), whatever case the target is written in.
    for again in (str(ZONE), str(ZONE).upper()):
        with pytest.raises(ScenarioError, match="already running"):
            book.start("room-warming", again, 5, T0 + timedelta(minutes=1))
    book.start("gateway-silent", str(GATEWAY), 1, T0)
    assert {r.name for r in book.active(T0)} == {"room-warming", "gateway-silent"}
    # Ended runs are pruned.
    assert [r.name for r in book.active(T0 + timedelta(minutes=1))] == ["room-warming"]
    assert book.active(T0 + timedelta(minutes=1)) == book.active(T0 + timedelta(seconds=61))
    assert book.active(T0 + timedelta(hours=4)) == []
    book.start("room-warming", str(ZONE), 5, T0 + timedelta(hours=4))  # ended, so it may again

    # A schedule naming a target the config does not have is refused up front.
    with pytest.raises(ScenarioError, match="gateway"):
        ScenarioBook(
            _config(
                ScheduledScenario(
                    name="gateway-silent", target="x", every_minutes=60, duration_minutes=5
                )
            )
        )
    assert set(NAMES) == {
        "room-warming",
        "door-left-open",
        "gateway-silent",
        "probe-silent",
        "defrost-off-schedule",
        "door-flood",
    }


# --- the control endpoint ----------------------------------------------------------------------


def _http(book: ScenarioBook, token: str | None) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=control_app(book, token))
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765")


async def test_control_app_post_get_and_token() -> None:
    book = ScenarioBook(CONFIG)
    async with _http(book, None) as http:
        assert (await http.get("/scenarios")).json() == {"runs": []}
        posted = await http.post(
            "/scenarios", json={"name": "room-warming", "target": str(ZONE), "minutes": 15}
        )
        assert posted.status_code == 201, posted.text
        run = posted.json()["run"]
        assert set(run) == {"name", "target", "startedAt", "endsAt"}
        assert (run["name"], run["target"]) == ("room-warming", str(ZONE))
        started = datetime.fromisoformat(run["startedAt"])
        assert abs((datetime.now(UTC) - started).total_seconds()) < 5
        assert datetime.fromisoformat(run["endsAt"]) - started == timedelta(minutes=15)
        assert (await http.get("/scenarios")).json() == {"runs": [run]}
        twice = await http.post(
            "/scenarios", json={"name": "room-warming", "target": str(ZONE), "minutes": 5}
        )
        assert twice.status_code == 422
        assert twice.json()["error"]["code"] == "invalid_scenario"
        assert "already running" in twice.json()["error"]["message"]

        # Only a JSON body is read (a browser form cannot send one without a preflight).
        door = json.dumps({"name": "door-left-open", "target": "rs-1", "minutes": 5}).encode()
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded"):
            headers = {"Content-Type": content_type} if content_type else {}
            wrong = await http.post("/scenarios", content=door, headers=headers)
            assert wrong.status_code == 415, content_type
            assert wrong.json()["error"]["code"] == "unsupported_media_type"
        charset = {"Content-Type": "application/json; charset=utf-8"}
        assert (await http.post("/scenarios", content=door, headers=charset)).status_code == 201

        # A body over 4 KiB is refused, with or without a Content-Length.
        big = json.dumps({"name": "gateway-silent", "target": "x" * 5000, "minutes": 5}).encode()
        jsonct = {"Content-Type": "application/json"}
        large = await http.post("/scenarios", content=big, headers=jsonct)
        assert large.status_code == 413
        assert large.json()["error"]["code"] == "body_too_large"

        async def chunks() -> AsyncIterator[bytes]:
            for start in range(0, len(big), 1000):
                yield big[start : start + 1000]

        streamed = await http.post("/scenarios", content=chunks(), headers=jsonct)
        assert streamed.status_code == 413

        for body in (
            {"name": "sauna", "target": str(ZONE), "minutes": 5},
            {"name": "door-left-open", "target": "nope", "minutes": 5},
            {"name": "gateway-silent", "target": str(GATEWAY), "minutes": 500},
            {"name": "gateway-silent", "target": str(GATEWAY), "minutes": True},
            {"name": "gateway-silent", "target": str(GATEWAY)},
            {"name": "gateway-silent", "target": 5, "minutes": 5},
            [1],
        ):
            refused = await http.post("/scenarios", json=body)
            assert refused.status_code == 422, body
            assert refused.json()["error"]["code"] == "invalid_scenario"
        garbage = await http.post(
            "/scenarios", content=b"{not json", headers={"Content-Type": "application/json"}
        )
        assert garbage.status_code == 422
    assert len(book.active(datetime.now(UTC))) == 2

    # A run that has ended is dropped from the list.
    ended = ScenarioBook(CONFIG)
    ended.start("door-left-open", "rs-1", 10, datetime.now(UTC) - timedelta(minutes=11))
    async with _http(ended, None) as http:
        assert (await http.get("/scenarios")).json() == {"runs": []}

    async with _http(ScenarioBook(CONFIG), "s3cret") as http:
        door = {"name": "door-left-open", "target": "rs-1", "minutes": 5}
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "s3cret"}):
            assert (await http.get("/scenarios", headers=headers)).status_code == 401
            denied = await http.post("/scenarios", json=door, headers=headers)
            assert denied.status_code == 401
            assert denied.json()["error"]["code"] == "unauthenticated"
        good = {"Authorization": "Bearer s3cret"}
        assert (await http.post("/scenarios", json=door, headers=good)).status_code == 201
        assert len((await http.get("/scenarios", headers=good)).json()["runs"]) == 1


async def test_control_app_without_a_token_serves_only_a_loopback_host() -> None:
    # A rebinding page reaches 127.0.0.1 under its own name, so its Host header gives it away.
    book = ScenarioBook(CONFIG)
    door = {"name": "door-left-open", "target": "rs-1", "minutes": 5}
    async with _http(book, None) as http:
        for host in ("attacker.example", "attacker.example:8765", "127.0.0.1.nip.io:8765"):
            got = await http.get("/scenarios", headers={"Host": host})
            assert got.status_code == 403, host
            assert got.json()["error"]["code"] == "host_not_allowed"
            posted = await http.post("/scenarios", json=door, headers={"Host": host})
            assert posted.status_code == 403, host
        assert book.active(datetime.now(UTC)) == []
        for host in ("127.0.0.1:8765", "localhost:8765", "LOCALHOST", "[::1]:8765", "127.0.0.2"):
            assert (await http.get("/scenarios", headers={"Host": host})).status_code == 200, host
    # With a token, any Host is served: the token is the check.
    async with _http(ScenarioBook(CONFIG), "s3cret") as http:
        headers = {"Host": "sim.internal:8765", "Authorization": "Bearer s3cret"}
        assert (await http.get("/scenarios", headers=headers)).status_code == 200


def test_control_endpoint_needs_a_token_off_loopback() -> None:
    open_sock = bind_control("0.0.0.0", 0)
    loop_sock = bind_control("127.0.0.1", 0)
    try:
        with pytest.raises(ScenarioError, match="token"):
            ControlEndpoint(open_sock, None)
        with pytest.raises(ScenarioError, match="token"):
            ControlEndpoint(open_sock, "")
        assert ControlEndpoint(open_sock, "s3cret").token == "s3cret"
        assert ControlEndpoint(loop_sock, None).token is None
    finally:
        open_sock.close()
        loop_sock.close()


# --- the CLI -----------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _serving(book: ScenarioBook, token: str | None) -> AsyncIterator[str]:
    sock = bind_control("127.0.0.1", 0)
    port = sock.getsockname()[1]
    server = control_server(book, token)
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    # Started before any CLI call: uvicorn's start-up lines go to whatever sys.stderr is when
    # they are logged, and a CliRunner in another thread would capture them into its output.
    for _ in range(500):  # up to 5 s
        if server.started or serving.done():
            break
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await serving


async def _cli(*args: str) -> tuple[int, str]:
    result = await asyncio.to_thread(TyperRunner().invoke, cli_app, list(args))
    return result.exit_code, result.output


async def test_scenario_cli_start_and_list() -> None:
    book = ScenarioBook(CONFIG)
    async with _serving(book, "tok") as url:
        code, out = await _cli("scenario", "list", "--url", url, "--token", "tok")
        assert (code, out.strip()) == (0, "No active scenarios")
        code, out = await _cli(
            "scenario", "start", "door-left-open", "--target", "rs-1", "--minutes", "10",
            "--url", url, "--token", "tok",
        )  # fmt: skip
        assert code == 0, out
        assert "door-left-open" in out and "rs-1" in out
        (run,) = book.active(datetime.now(UTC))
        assert run.ends_at - run.started_at == timedelta(minutes=10)

        code, out = await _cli("scenario", "list", "--url", url, "--token", "tok")
        ends_at = run.model_dump(mode="json", by_alias=True)["endsAt"]
        assert code == 0 and "door-left-open" in out and ends_at in out

        code, out = await _cli(
            "scenario", "start", "sauna", "--target", "rs-1", "--minutes", "10",
            "--url", url, "--token", "tok",
        )  # fmt: skip
        assert code == 1 and "unknown scenario" in out
        code, out = await _cli("scenario", "list", "--url", url, "--token", "nope")
        assert code == 1 and "token" in out.lower()

    code, out = await _cli("scenario", "list", "--url", url)  # nothing listens now
    assert code == 1 and "sentrel simulate" in out


def _write_config(tmp_path: Path, config: SimulatorConfig) -> Path:
    path = tmp_path / "sim.json"
    path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    return path


async def test_simulate_refuses_open_control_without_token(tmp_path: Path) -> None:
    path = _write_config(tmp_path, CONFIG)
    code, out = await _cli("simulate", "--config", str(path), "--control-host", "0.0.0.0")
    assert code == 1 and "--control-token" in out
    # With --once nothing is served, so no token is needed (here the broker then refuses).
    refused = _write_config(
        tmp_path, CONFIG.model_copy(update={"broker_url": "mqtt://127.0.0.1:1"})
    )
    code, out = await _cli(
        "simulate", "--config", str(refused), "--once", "--control-host", "0.0.0.0"
    )
    assert code == 1 and "Broker error" in out and "token" not in out
    # A schedule whose target the config lacks is refused before anything connects.
    bad = CONFIG.model_copy(
        update={
            "scenarios": [
                ScheduledScenario(
                    name="room-warming", target=str(uuid.uuid4()), every_minutes=60,
                    duration_minutes=15,
                )
            ]
        }
    )  # fmt: skip
    code, out = await _cli("simulate", "--config", str(_write_config(tmp_path, bad)), "--once")
    assert code == 1 and "zone" in out


async def test_run_warns_when_a_schedule_meets_a_slow_tick(
    caplog: pytest.LogCaptureFixture,
) -> None:
    warming = ScheduledScenario(
        name="room-warming", target=str(ZONE), every_minutes=60, duration_minutes=15
    )
    refused = CONFIG.model_copy(update={"broker_url": "mqtt://127.0.0.1:1"})  # nothing listens
    for config, interval, warned in (
        (refused.model_copy(update={"scenarios": [warming]}), 90.0, True),
        (refused.model_copy(update={"scenarios": [warming]}), 60.0, False),
        (refused, 90.0, False),
    ):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="sentrel.simulator"):
            with pytest.raises(aiomqtt.MqttError):
                await simulator.run(config, interval_s=interval, once=True)
        assert any("schedule" in r.getMessage() for r in caplog.records) is warned, interval


# --- the seed ----------------------------------------------------------------------------------


async def test_seed_writes_zone_ids_and_default_schedule(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", "seed-password-for-tests")
    path = tmp_path / "simulator.json"
    result = await cli_runner.invoke(["seed", "--simulator-config", str(path)])
    assert result.exit_code == 0, result.output
    config = SimulatorConfig.load(path)

    zones = {
        r.external_id: r.zone_id
        for r in await owner_conn.execute(text("select external_id, zone_id from devices"))
    }
    devices = [d for g in config.gateways for d in g.devices]
    assert devices and all(d.zone_id == zones[d.external_id] for d in devices)

    first_zone = (
        await owner_conn.execute(
            text(
                "select z.id from zones z join sites s on s.id = z.site_id "
                "where s.slug = 'quayside-hub' and z.name = 'Blast Freezer 1'"
            )
        )
    ).scalar_one()
    # The silent gateway is at the tenant's second site, so the warming room and the open door
    # keep reporting while it is quiet.
    gateway = (
        await owner_conn.execute(
            text("select id from gateways where hardware_id = 'gw-ridge-depot'")
        )
    ).scalar_one()
    assert config.scenarios == [
        ScheduledScenario(
            name="room-warming", target=str(first_zone), every_minutes=60, duration_minutes=20
        ),
        ScheduledScenario(
            name="door-left-open",
            target="quayside-hub-1-rs",
            every_minutes=60,
            duration_minutes=15,
            offset_minutes=5,
        ),
        ScheduledScenario(
            name="gateway-silent", target=str(gateway), every_minutes=60, duration_minutes=20
        ),
    ]
    # All three are active together each hour, from :05 to :20.
    at = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
    book = ScenarioBook(config)
    for minute in range(13):  # a tick a minute, as the simulator ticks
        book.start_due(at + timedelta(minutes=minute))
    assert {run.name for run in book.active(at + timedelta(minutes=12))} == {
        "room-warming",
        "door-left-open",
        "gateway-silent",
    }
    # every target is one the config has (ScenarioBook above would have refused one it lacks)
    # Twenty minutes of gateway silence outlasts the room sensors' silence threshold.
    interval = (
        await owner_conn.execute(
            text("select reporting_interval_seconds from device_types where name = 'Room sensor'")
        )
    ).scalar()
    assert interval is not None and 3 * interval < 20 * 60


async def test_seed_leaves_gateway_silent_out_without_another_gateway(
    cli_runner: CliRunner,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", "seed-password-for-tests")
    result = await cli_runner.invoke(["seed"])
    assert result.exit_code == 0, result.output
    # Only the warming site's own gateways are left in the first tenant.
    await owner_conn.execute(
        text("update gateways set deleted_at = now() where hardware_id = 'gw-ridge-depot'")
    )
    async with system_session() as session:
        config = await simulator_config(session, "mqtt://localhost:1883")
    names = [entry["name"] for entry in config["scenarios"]]  # type: ignore[union-attr]
    assert names == ["room-warming", "door-left-open"]
    assert any("gateway-silent" in r.getMessage() for r in caplog.records)
