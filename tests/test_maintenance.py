"""``POST /internal/maintenance/partitions`` and the scheduler that calls it."""

from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel import scheduler
from sentrel.settings import Settings
from sentrel.telemetry import partitions
from tests.conftest import TEST_SCHEDULER_SECRET

URL = "/internal/maintenance/partitions"
AUTH = {"Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"}


class _Stop(Exception):
    pass


async def _exists(conn: AsyncConnection, name: str) -> bool:
    return (await conn.scalar(text("select to_regclass(:n)"), {"n": name})) is not None


async def test_maintenance_ensures_and_drops(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    today = datetime.now(UTC).date()
    current, following = sorted(partitions.current_and_next_month(today))
    await owner_conn.execute(
        text("select sentrel_ensure_reception_partition(:m)"), {"m": date(2020, 1, 1)}
    )
    name = f"telemetry_y{current:%Y}m{current:%m}"
    await owner_conn.execute(text(f"drop table if exists {name}"))  # noqa: S608
    assert not await _exists(owner_conn, name)
    # A stale cache says the month is there; the route must not trust it.
    partitions._ensured.add(("telemetry", current))

    response = await client.post(URL, headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ensured"] == [
        f"telemetry:{current:%Y-%m}",
        f"telemetry:{following:%Y-%m}",
        f"receptions:{current:%Y-%m}",
        f"receptions:{following:%Y-%m}",
    ]
    assert body["dropped"] == ["receptions_y2020m01"]
    assert await _exists(owner_conn, name)
    assert not await _exists(owner_conn, "receptions_y2020m01")


async def test_maintenance_requires_scheduler_secret(client: httpx.AsyncClient) -> None:
    assert (await client.post(URL)).status_code == 401
    wrong = await client.post(URL, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthenticated"


def _settings(app: ASGIApp) -> Settings:
    settings: Settings = app.app.state.settings  # type: ignore[attr-defined]
    return settings


class _Clock:
    """A fake monotonic clock that the fake sleep advances."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


async def test_scheduler_once_calls_every_job(app: ASGIApp) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    clock = _Clock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ok = await scheduler.run(
            _settings(app), once=True, client=http, sleep=clock.sleep, clock=clock
        )
    assert ok is True
    assert [(r.method, r.url.path) for r in seen] == [
        ("POST", "/internal/maintenance/partitions"),
        ("POST", "/internal/alarms/sweep"),
        ("POST", "/internal/vendors/pull"),
        ("POST", "/internal/control/tick"),
        ("POST", "/internal/vendors/events"),
    ]
    assert all(r.headers["authorization"] == f"Bearer {TEST_SCHEDULER_SECRET}" for r in seen)
    assert clock.sleeps == []


async def test_scheduler_once_reports_a_failed_job(app: ASGIApp) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/alarms/sweep":
            return httpx.Response(500, json={"error": {"code": "internal_error"}})
        return httpx.Response(200, json={})

    clock = _Clock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ok = await scheduler.run(
            _settings(app), once=True, client=http, sleep=clock.sleep, clock=clock
        )
    assert ok is False


async def test_scheduler_runs_both_jobs_and_survives_one_failing(app: ASGIApp) -> None:
    """Maintenance always fails, yet the sweep keeps its own cadence, and maintenance is
    retried on its own interval (not every sweep)."""
    calls: list[tuple[str, float]] = []
    clock = _Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, clock.now - 1000.0))
        if request.url.path == "/internal/maintenance/partitions":
            return httpx.Response(500, json={"error": {"code": "internal_error"}})
        return httpx.Response(200, json={"raised": 0})

    async def sleep(seconds: float) -> None:
        await clock.sleep(seconds)
        if clock.now - 1000.0 > 250:
            raise _Stop

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(_Stop):
            await scheduler.run(
                _settings(app),
                maintenance_interval_s=100,
                sweep_interval_s=60,
                pull_interval_s=1000,
                tick_interval_s=1000,
                client=http,
                sleep=sleep,
                clock=clock,
            )
    maintenance = [t for path, t in calls if path == "/internal/maintenance/partitions"]
    sweeps = [t for path, t in calls if path == "/internal/alarms/sweep"]
    assert maintenance == [0, 100, 200]
    assert sweeps == [0, 60, 120, 180, 240]
    assert clock.sleeps == [60, 40, 20, 60, 20, 40, 60]


async def test_scheduler_survives_a_raising_job(app: ASGIApp) -> None:
    """A transport error (not an HTTP status) in one job is logged, and the other job runs."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/internal/maintenance/partitions":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={})

    clock = _Clock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ok = await scheduler.run(
            _settings(app), once=True, client=http, sleep=clock.sleep, clock=clock
        )
    assert ok is False
    assert seen == [
        "/internal/maintenance/partitions",
        "/internal/alarms/sweep",
        "/internal/vendors/pull",
        "/internal/control/tick",
        "/internal/vendors/events",
    ]


async def test_scheduler_runs_the_tick_after_the_pull(app: ASGIApp) -> None:
    """The control tick runs after the vendor pull, on its own interval."""
    calls: list[tuple[str, float]] = []
    clock = _Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, clock.now - 1000.0))
        return httpx.Response(200, json={})

    async def sleep(seconds: float) -> None:
        await clock.sleep(seconds)
        if clock.now - 1000.0 > 100:
            raise _Stop

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(_Stop):
            await scheduler.run(
                _settings(app),
                maintenance_interval_s=1000,
                sweep_interval_s=1000,
                pull_interval_s=1000,
                tick_interval_s=30,
                events_interval_s=1000,
                client=http,
                sleep=sleep,
                clock=clock,
            )
    assert calls == [
        ("/internal/maintenance/partitions", 0),
        ("/internal/alarms/sweep", 0),
        ("/internal/vendors/pull", 0),
        ("/internal/control/tick", 0),
        ("/internal/vendors/events", 0),
        ("/internal/control/tick", 30),
        ("/internal/control/tick", 60),
        ("/internal/control/tick", 90),
    ]
