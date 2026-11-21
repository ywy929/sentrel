"""The vendor lane end to end: a fake cloud on a real port (uvicorn, in this process), an
integration, gateway and devices created through the API, then pulls and sweeps driven by hand.

Nothing here starts the broker, so none of it is marked ``e2e``.
"""

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sentrel.alarms import silence
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors import polarbase as fake_polarbase
from sentrel.fakevendors.data import FakeConfig, FakeDevice
from sentrel.tenancy.models import Tenant
from sentrel.vendors import pull
from sentrel.vendors.http import VendorHttp
from tests.conftest import auth_headers
from tests.factories import make_site, make_tenant, make_user, make_zone

API = "/api/v1"
SECRET = "e2e-vendor-secret"
REF = "E2E_KEY"


class Clock:
    """The fake cloud's clock and the test's ``now`` are one value, moved by hand."""

    def __init__(self) -> None:
        self.at = datetime.now(UTC).replace(microsecond=0)

    def __call__(self) -> datetime:
        return self.at

    def advance(self, seconds: int) -> datetime:
        self.at += timedelta(seconds=seconds)
        return self.at


class _CountStatus:
    """ASGI wrapper that counts the responses a fake cloud gave per status code."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.seen: dict[int, int] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def counting(message: Message) -> None:
            if message["type"] == "http.response.start":
                self.seen[message["status"]] = self.seen.get(message["status"], 0) + 1
            await send(message)

        await self.app(scope, receive, counting)


class Cloud:
    """A fake vendor cloud served by uvicorn on ``port``; ``stop`` and ``start`` can repeat.

    The first start binds a free port itself and hands the socket to uvicorn, so no other
    process can take the port between choosing and serving it; later starts rebind it."""

    def __init__(self, app: ASGIApp) -> None:
        self._app, self.port = app, 0
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None
        self._sock: socket.socket | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        self.port, self._sock = int(sock.getsockname()[1]), sock
        config = uvicorn.Config(self._app, log_level="warning", lifespan="off")
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        for _ in range(200):
            if self._server.started:
                return
            await asyncio.sleep(0.025)
        raise AssertionError("the fake cloud did not start")

    async def stop(self) -> None:
        assert self._server is not None and self._task is not None
        self._server.should_exit = True
        await self._task
        assert self._sock is not None
        self._sock.close()
        self._server = self._task = self._sock = None


@asynccontextmanager
async def serving(app: FastAPI | _CountStatus) -> AsyncIterator[Cloud]:
    cloud = Cloud(app)
    await cloud.start()
    try:
        yield cloud
    finally:
        if cloud._server is not None:
            await cloud.stop()


async def _pull_due(now: datetime, *, sleep: bool = False) -> pull.PullRunCounts:
    async def no_sleep(_: float) -> None:
        return None

    async with httpx.AsyncClient(timeout=5) as client:
        http = VendorHttp(client) if sleep else VendorHttp(client, sleep=no_sleep)
        return await pull.pull_due(now, http=http)


@pytest.fixture(autouse=True)
def vendor_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"SENTREL_VENDOR_SECRET_{REF}", SECRET)


class Lane:
    """One tenant with a vendor integration, a vendor gateway and its devices, made through
    the API (the site and zone, which have nothing vendor about them, are inserted)."""

    def __init__(self, client: httpx.AsyncClient, tenant: Tenant, headers: dict[str, str]) -> None:
        self.client, self.tenant, self.headers = client, tenant, headers
        self.device_ids: dict[str, str] = {}
        self.gateway_id = ""

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.post(f"{API}{path}", json=body, headers=self.headers)
        assert response.status_code == 201, response.text
        out: dict[str, Any] = response.json()
        return out

    async def get(self, path: str) -> Any:
        response = await self.client.get(f"{API}{path}", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    async def build(
        self,
        vendor: str,
        base_url: str,
        vendor_ids: list[str],
        *,
        rules: list[dict[str, str]] | None = None,
        interval: int = 60,
    ) -> None:
        site = await make_site(self.tenant)
        zone = await make_zone(site)
        integration = await self.post(
            "/integrations",
            {
                "vendor": vendor,
                "name": f"{vendor} cloud",
                "baseUrl": base_url,
                "credentialRef": REF,
                "pullIntervalSeconds": interval,
            },
        )
        assert integration["credentialPresent"] is True
        device_type = await self.post(
            "/device-types",
            {
                "name": "Room sensor",
                "channels": [
                    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
                    {"key": "air.humidity", "dataType": "number", "unit": "%"},
                    {"key": "door.open", "dataType": "boolean"},
                ],
                "alarmRules": rules or [],
                "reportingIntervalSeconds": 60,
            },
        )
        gateway = await self.post(
            f"/sites/{site.id}/gateways",
            {"kind": "vendor_cloud", "name": "Vendor cloud", "integrationId": integration["id"]},
        )
        self.gateway_id = gateway["id"]
        for vendor_id in vendor_ids:
            device = await self.post(
                "/devices",
                {
                    "zoneId": str(zone.id),
                    "deviceTypeId": device_type["id"],
                    "gatewayId": gateway["id"],
                    "externalId": vendor_id,
                    "name": f"Device {vendor_id}",
                },
            )
            self.device_ids[vendor_id] = device["id"]

    async def latest(self, vendor_id: str) -> dict[str, Any]:
        body = await self.get(f"/devices/{self.device_ids[vendor_id]}/telemetry/latest")
        return {r["key"]: r["value"] for r in body["readings"]}

    async def open_alarms(self) -> list[tuple[str, str, str]]:
        body = await self.get("/alarms?limit=200")
        return sorted((a["kind"], a["ruleKey"], a["target"]["type"]) for a in body["items"])

    async def all_alarms(self) -> list[tuple[str, str]]:
        """Every alarm, open or cleared, as (kind, status)."""
        open_ = await self.get("/alarms?limit=200")
        cleared = await self.get("/alarms?status=cleared&limit=200")
        return sorted((a["kind"], a["status"]) for a in open_["items"] + cleared["items"])


@pytest.fixture
async def lane(client: httpx.AsyncClient) -> Lane:
    tenant = await make_tenant("acme")
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    return Lane(client, tenant, auth_headers(admin, tenant))


def _room(vendor_id: str) -> FakeDevice:
    # A warm room (the default is chilled), so the tests' 8 C limit is over threshold.
    return FakeDevice(vendor_id=vendor_id, kind="room", room_temp_c=21)


async def test_e2e_polarbase_pull_to_latest_and_alarm(lane: Lane) -> None:
    clock = Clock()
    config = FakeConfig(secret=SECRET, devices=[_room("pb-room-1"), _room("pb-room-2")])
    async with serving(fake_polarbase.create_app(config, clock=clock)) as cloud:
        # The fake room reads about 21 C, so a limit of 8 is over threshold.
        rule = {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"}
        await lane.build("polarbase", cloud.url, ["pb-room-1", "pb-room-2"], rules=[rule])
        counts = await _pull_due(clock.at)
    assert (counts.integrations, counts.gateways, counts.ok, counts.failed) == (1, 1, 1, 0)
    assert counts.written > 0
    for vendor_id in ("pb-room-1", "pb-room-2"):
        latest = await lane.latest(vendor_id)
        assert set(latest) == {"air.temperature", "air.humidity", "door.open"}
        assert all(v is not None for v in latest.values())
    alarms = await lane.open_alarms()
    assert alarms == [("threshold", "threshold:temp_high", "device")] * 2
    gateway = await lane.get(f"/gateways/{lane.gateway_id}")
    assert gateway["pull"]["consecutiveFailures"] == 0
    assert gateway["pull"]["lastError"] is None


async def test_e2e_chillnet_rate_limited_pull_still_completes(lane: Lane) -> None:
    clock = Clock()
    ids = ["cn-room-1", "cn-room-2", "cn-room-3"]
    config = FakeConfig(secret=SECRET, devices=[_room(i) for i in ids], rate_limit_per_s=1)
    counted = _CountStatus(fake_chillnet.create_app(config, clock=clock))
    async with serving(counted) as cloud:
        await lane.build("chillnet", cloud.url, ids)
        # Real sleeps: the 429s carry Retry-After: 1, which the pull honours.
        counts = await _pull_due(clock.at, sleep=True)
    assert counted.seen.get(429, 0) >= 1
    assert (counts.ok, counts.failed, counts.errored) == (1, 0, 0)
    for vendor_id in ids:
        assert (await lane.latest(vendor_id))["air.temperature"] is not None


async def test_e2e_vendor_outage_raises_feed_failure_not_silence(lane: Lane) -> None:
    clock = Clock()
    ids = ["pb-room-1", "pb-room-2"]
    config = FakeConfig(secret=SECRET, devices=[_room(i) for i in ids])
    app = fake_polarbase.create_app(config, clock=clock)
    async with serving(app) as cloud:
        await lane.build("polarbase", cloud.url, ids)
        assert (await _pull_due(clock.at)).ok == 1
        await cloud.stop()

        # Three failed pulls, a minute apart: the feed is down.
        for _ in range(3):
            counts = await _pull_due(clock.advance(61))
            assert (counts.ok, counts.failed) == (0, 1)
        # Long enough for the devices to be silent (3 x 60 s), were the feed not down.
        sweep = await silence.sweep_tenant(UUID(str(lane.tenant.id)), clock.advance(70))
        assert (sweep.feeds_down, sweep.suppressed) == (1, 2)
        assert await lane.open_alarms() == [("feed_failure", "feed_failure", "gateway")]

        # The vendor comes back: the next pull and sweep clear the feed alarm, and the devices,
        # now fresh, raise nothing.
        await cloud.start()
        assert (await _pull_due(clock.advance(61))).ok == 1
        sweep = await silence.sweep_tenant(UUID(str(lane.tenant.id)), clock.at)
        assert sweep.feeds_down == 0
        assert await lane.open_alarms() == []
        alarms = await lane.get("/alarms?status=cleared")
        assert [(a["ruleKey"], a["clearReason"]) for a in alarms["items"]] == [
            ("feed_failure", "recovered")
        ]


async def _minute(lane: Lane, clock: Clock) -> tuple[silence.SweepCounts, pull.PullRunCounts]:
    """One scheduler tick a minute later: the sweep first, then the pull (as the scheduler)."""
    clock.advance(60)
    sweep = await silence.sweep_tenant(UUID(str(lane.tenant.id)), clock.at)
    return sweep, await _pull_due(clock.at)


async def test_e2e_default_interval_healthy_feed_raises_no_silence(lane: Lane) -> None:
    """The type's threshold is 180 s, but a vendor device's latest reading is up to one pull
    interval (300 s) old by design: swept every minute, it never goes silent."""
    clock = Clock()
    ids = ["pb-room-1", "pb-room-2"]
    config = FakeConfig(secret=SECRET, devices=[_room(i) for i in ids])
    async with serving(fake_polarbase.create_app(config, clock=clock)) as cloud:
        await lane.build("polarbase", cloud.url, ids, interval=300)
        assert (await _pull_due(clock.at)).ok == 1
        pulls = 0
        for _ in range(20):
            sweep, counts = await _minute(lane, clock)
            assert (sweep.raised, sweep.suppressed, counts.failed) == (0, 0, 0)
            assert await lane.all_alarms() == []
            pulls += counts.ok
    assert pulls == 4  # every 300 s


async def test_e2e_outage_swept_every_minute_raises_only_feed_failure(lane: Lane) -> None:
    """Through an outage at the default interval (a failed pull every 300 s, a sweep every
    minute), no device silence alarm is ever raised: one feed_failure, cleared on recovery."""
    clock = Clock()
    ids = ["pb-room-1", "pb-room-2"]
    config = FakeConfig(secret=SECRET, devices=[_room(i) for i in ids])
    async with serving(fake_polarbase.create_app(config, clock=clock)) as cloud:
        await lane.build("polarbase", cloud.url, ids, interval=300)
        assert (await _pull_due(clock.at)).ok == 1
        await cloud.stop()
        failed, feed_seen = 0, False
        for minute in range(1, 27):
            if minute == 22:
                await cloud.start()  # the next pull (minute 25) succeeds
            sweep, counts = await _minute(lane, clock)
            alarms = await lane.all_alarms()
            assert [a for a in alarms if a[0] == "silence"] == [], minute
            assert len([a for a in alarms if a[0] == "feed_failure"]) <= 1
            feed_seen = feed_seen or ("feed_failure", "active") in alarms
            failed += counts.failed
    assert failed == 4  # minutes 5, 10, 15 and 20; down from the sweep at minute 16
    assert feed_seen
    assert await lane.all_alarms() == [("feed_failure", "cleared")]
    cleared = await lane.get("/alarms?status=cleared")
    assert [(a["ruleKey"], a["clearReason"]) for a in cleared["items"]] == [
        ("feed_failure", "recovered")
    ]
