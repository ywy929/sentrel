"""The simulator retries its first broker connection, and only that one."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiomqtt
import pytest
from typer.testing import CliRunner as TyperRunner

from sentrel import simulator
from sentrel.cli import app as cli_app
from sentrel.simulator import SimDevice, SimGateway, SimulatorConfig

CONFIG = SimulatorConfig(
    broker_url="mqtt://broker.invalid:1883",
    gateways=[
        SimGateway(
            gateway_id=uuid.uuid4(),
            kind="self_reporting",
            password="gk_x",
            devices=[SimDevice(external_id="rs-1", decoder="passthrough", channels=[])],
        )
    ],
)


class FakeClient:
    """Enough of ``aiomqtt.Client`` for a run: connects (or is refused), subscribes, publishes."""

    def __init__(self, refuse: bool, lose_link: asyncio.Event | None = None) -> None:
        self.refuse = refuse
        self.lose_link = lose_link
        self.published: list[str] = []

    async def __aenter__(self) -> "FakeClient":
        if self.refuse:
            raise aiomqtt.MqttError("Connection refused: Not authorized")
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def subscribe(self, topic: str, qos: int = 0) -> list[int]:
        return [qos]

    async def publish(self, topic: str, payload: bytes, **kwargs: Any) -> None:
        self.published.append(topic)

    @property
    def messages(self) -> AsyncIterator[object]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[object]:
        if self.lose_link is not None:
            await self.lose_link.wait()
            raise aiomqtt.MqttError("Disconnected during message iteration")
        await asyncio.Event().wait()  # no downlinks; wait until cancelled
        yield  # pragma: no cover - makes this an async generator


class Factory:
    """Refuses the first ``refusals`` connections, then hands out working clients."""

    def __init__(self, refusals: int, lose_link: asyncio.Event | None = None) -> None:
        self.refusals = refusals
        self.lose_link = lose_link
        self.made: list[FakeClient] = []

    def __call__(self, **kwargs: Any) -> FakeClient:
        client = FakeClient(refuse=len(self.made) < self.refusals, lose_link=self.lose_link)
        self.made.append(client)
        return client


class Clock:
    """A fake monotonic clock that only advances when the run sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


async def test_simulator_retries_initial_connect(caplog: pytest.LogCaptureFixture) -> None:
    factory, clock = Factory(refusals=2), Clock()
    caplog.set_level("WARNING", logger="sentrel.simulator")
    await simulator.run(CONFIG, once=True, client_factory=factory, sleep=clock.sleep, clock=clock)
    assert clock.slept == [1, 2]
    assert len(factory.made) == 3
    assert factory.made[-1].published  # the third client connected and published
    retries = [r.getMessage() for r in caplog.records if "retry" in r.getMessage()]
    assert len(retries) == 2
    assert "Not authorized" in retries[0]


async def test_simulator_gives_up_after_budget() -> None:
    factory, clock = Factory(refusals=1000), Clock()
    with pytest.raises(aiomqtt.MqttError):
        await simulator.run(
            CONFIG, once=True, client_factory=factory, sleep=clock.sleep, clock=clock
        )
    assert clock.slept[:5] == [1, 2, 4, 8, 10]
    assert set(clock.slept[5:]) == {10}
    assert sum(clock.slept) <= 120
    assert sum(clock.slept) + 10 > 120  # it used the budget, not less


async def test_no_retry_fails_on_the_first_refusal() -> None:
    factory, clock = Factory(refusals=1), Clock()
    with pytest.raises(aiomqtt.MqttError):
        await simulator.run(
            CONFIG,
            once=True,
            retry=False,
            client_factory=factory,
            sleep=clock.sleep,
            clock=clock,
        )
    assert clock.slept == []
    assert len(factory.made) == 1


async def test_lost_link_after_start_still_raises() -> None:
    lose_link = asyncio.Event()
    factory, clock = Factory(refusals=0, lose_link=lose_link), Clock()
    lose_link.set()
    with pytest.raises(aiomqtt.MqttError, match="Disconnected"):
        await asyncio.wait_for(
            simulator.run(
                CONFIG, interval_s=0.01, client_factory=factory, sleep=clock.sleep, clock=clock
            ),
            timeout=5,
        )
    assert len(factory.made) == 1  # no reconnect
    assert clock.slept == []


def test_simulate_cli_passes_no_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sim.json"
    path.write_text(json.dumps(CONFIG.model_dump(mode="json", by_alias=True)), encoding="utf-8")
    seen: list[bool] = []

    async def fake_run(config: SimulatorConfig, **kwargs: Any) -> None:
        seen.append(kwargs["retry"])

    monkeypatch.setattr(simulator, "run", fake_run)
    runner = TyperRunner()
    assert runner.invoke(cli_app, ["simulate", "--config", str(path), "--once"]).exit_code == 0
    result = runner.invoke(cli_app, ["simulate", "--config", str(path), "--once", "--no-retry"])
    assert result.exit_code == 0, result.output
    assert seen == [True, False]


async def test_each_gateway_gets_its_own_backoff_and_budget() -> None:
    first, second = (
        SimGateway(
            gateway_id=uuid.uuid4(),
            kind="self_reporting",
            password="gk_x",
            devices=[SimDevice(external_id=f"rs-{n}", decoder="passthrough", channels=[])],
        )
        for n in (1, 2)
    )
    config = SimulatorConfig(broker_url="mqtt://broker.invalid:1883", gateways=[first, second])
    # Ten refusals each: 1+2+4+8+10*6 = 75 s per gateway, 150 s together (over one budget).
    refusals = {str(first.gateway_id): 10, str(second.gateway_id): 10}
    made: list[str] = []

    def factory(**kwargs: Any) -> FakeClient:
        made.append(kwargs["username"])
        left = refusals[kwargs["username"]]
        refusals[kwargs["username"]] = left - 1
        return FakeClient(refuse=left > 0)

    clock = Clock()
    await simulator.run(config, once=True, client_factory=factory, sleep=clock.sleep, clock=clock)
    per_gateway = [1, 2, 4, 8, 10, 10, 10, 10, 10, 10]
    assert clock.slept == per_gateway + per_gateway  # the second starts again at 1 s
    assert len(made) == 22
