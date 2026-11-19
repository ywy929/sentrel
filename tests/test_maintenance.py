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


async def test_scheduler_once_calls_maintenance(app: ASGIApp) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ensured": ["telemetry:2026-11"], "dropped": []})

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await scheduler.run(_settings(app), once=True, client=http, sleep=fake_sleep)
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/internal/maintenance/partitions"
    assert seen[0].headers["authorization"] == f"Bearer {TEST_SCHEDULER_SECRET}"
    assert sleeps == []


async def test_scheduler_survives_failure(app: ASGIApp) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500, json={"error": {"code": "internal_error"}})
        return httpx.Response(200, json={"ensured": [], "dropped": []})

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise _Stop

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(_Stop):
            await scheduler.run(_settings(app), interval_s=5, client=http, sleep=fake_sleep)
    assert calls == 2
    assert sleeps == [5, 5]
