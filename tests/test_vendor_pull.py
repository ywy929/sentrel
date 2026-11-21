"""The scheduled vendor pull: claim, fetch with no transaction open, write per device, record.

The fake vendor clouds run in-process through ``httpx.ASGITransport``; their clock follows
the test's ``now``, which the tests drive by hand.
"""

import asyncio
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette.types import ASGIApp

from sentrel import scheduler
from sentrel.alarms.models import Alarm
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session
from sentrel.devices.models import Device, Gateway
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors import polarbase as fake_polarbase
from sentrel.fakevendors.data import FakeConfig, FakeDevice
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from sentrel.vendors import base, pull
from sentrel.vendors.base import Capabilities, Snapshot
from sentrel.vendors.http import VendorHttp
from sentrel.vendors.models import VendorIntegration
from sentrel.vendors.polarbase import PolarbaseAdapter
from tests.conftest import TEST_SCHEDULER_SECRET, auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_integration,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

NOW = datetime(2026, 11, 20, 12, 0, 30, tzinfo=UTC)
BASE = "http://vendor.test"
SECRET = "s3cret-vendor-key"
REF = "POLAR_KEY"
ROOM_KEYS = 3  # air.temperature, air.humidity, door.open


class Clock:
    def __init__(self, at: datetime = NOW) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class Faults(httpx.AsyncBaseTransport):
    """Wraps the fake cloud's transport; ``fail`` decides per request whether to answer 5xx."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.fail: Callable[[httpx.Request], bool] = lambda _: False
        self.requests = 0
        self.on_request: Callable[[], None] = lambda: None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        self.on_request()
        if self.fail(request):
            return httpx.Response(503, json={"detail": "down"})
        return await self.inner.handle_async_request(request)


@dataclass
class World:
    tenant: Tenant
    integration: VendorIntegration
    gateway: Gateway
    devices: list[Device]
    clock: Clock
    faults: Faults
    http: VendorHttp


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
def secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"SENTREL_VENDOR_SECRET_{REF}", SECRET)


async def _world(
    *,
    vendor: str = "polarbase",
    lag_seconds: int = 0,
    vendor_devices: Sequence[str] = ("room-1",),
    our_devices: Sequence[str] = ("room-1",),
    fake_secret: str = SECRET,
    slug: str = "acme",
    rules: list[dict[str, Any]] | None = None,
    rate_limit_per_s: float | None = None,
) -> World:
    clock = Clock()
    config = FakeConfig(
        secret=fake_secret,
        devices=[FakeDevice(vendor_id=v, kind="room") for v in vendor_devices],
        lag_seconds=lag_seconds,
        rate_limit_per_s=rate_limit_per_s,
    )
    fake = fake_chillnet if vendor.startswith("chillnet") else fake_polarbase
    faults = Faults(httpx.ASGITransport(app=fake.create_app(config, clock=clock)))
    client = httpx.AsyncClient(transport=faults, base_url=BASE)
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    zone = await make_zone(site)
    device_type = await make_device_type(tenant)
    if rules is not None:
        async with system_session() as s:
            await s.execute(
                update(DeviceType).where(DeviceType.id == device_type.id).values(alarm_rules=rules)
            )
    integration = await make_integration(tenant, vendor=vendor, base_url=BASE, credential_ref=REF)
    gateway = await make_gateway(site, kind="vendor_cloud", integration=integration)
    devices = [
        await make_device(zone, device_type, ext, f"Device {ext}", gateway=gateway)
        for ext in our_devices
    ]
    http = VendorHttp(client, sleep=_no_sleep)
    return World(tenant, integration, gateway, devices, clock, faults, http)


async def _pull(w: World, at: datetime | None = None) -> pull.PullOutcome:
    if at is not None:
        w.clock.at = at
    return await pull.pull_gateway(w.tenant.id, w.gateway.id, now=w.clock.at, http=w.http)


async def _gateway(w: World) -> Gateway:
    async with system_session() as s:
        return (await s.scalars(select(Gateway).where(Gateway.id == w.gateway.id))).one()


async def _integration(w: World) -> VendorIntegration:
    async with system_session() as s:
        return (
            await s.scalars(
                select(VendorIntegration).where(VendorIntegration.id == w.integration.id)
            )
        ).one()


async def _stamps(conn: AsyncConnection, device: Device) -> list[datetime]:
    rows = await conn.scalars(
        text("select distinct ts from telemetry where device_id = :d order by ts"),
        {"d": device.id},
    )
    return list(rows)


async def _rows(conn: AsyncConnection) -> int:
    return int(await conn.scalar(text("select count(*) from telemetry")) or 0)


def _minute(h: int, m: int) -> datetime:
    return datetime(2026, 11, 20, h, m, tzinfo=UTC)


# ---- the window ------------------------------------------------------------------------


async def test_first_pull_writes_last_hour_and_sets_last_pulled(
    secret: None, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    outcome = await _pull(w)
    assert outcome == pull.PullOutcome(
        status="ok", written=60 * ROOM_KEYS, duplicates=0, dropped=0, devices=1, error_class=None
    )
    stamps = await _stamps(owner_conn, w.devices[0])
    assert stamps[0] == _minute(11, 1)  # since = now - 1 h = 11:00:30
    assert stamps[-1] == _minute(12, 0)
    g = await _gateway(w)
    assert g.last_pulled_at == NOW
    assert g.last_pull_attempt_at == NOW
    assert g.pull_lease_until is None
    assert g.consecutive_pull_failures == 0
    assert g.last_pull_error is None


async def test_second_pull_uses_margin_and_captures_late_reading(
    secret: None, owner_conn: AsyncConnection
) -> None:
    w = await _world(lag_seconds=600)  # polarbase margin is 1800 s
    first = await _pull(w)
    assert first.written == 50 * ROOM_KEYS  # 11:01 .. 11:50; the rest is still inside the lag
    later = NOW + timedelta(minutes=5)
    second = await _pull(w, later)
    # since = 12:00:30 - 30 min: 11:31 .. 11:55 seen, of which 11:51 .. 11:55 are new.
    assert (second.status, second.written, second.duplicates) == (
        "ok",
        5 * ROOM_KEYS,
        20 * ROOM_KEYS,
    )
    stamps = await _stamps(owner_conn, w.devices[0])
    # 11:52 was stamped before the first pull ran but published after it: the margin caught it.
    assert _minute(11, 52) in stamps
    assert stamps[-1] == _minute(11, 55)
    assert (await _gateway(w)).last_pulled_at == later


class TightPolarbase(PolarbaseAdapter):
    slug = "polarbase-tight"

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(filters_by_time=False, pull_margin_seconds=60, page_size=200)


async def test_margin_shorter_than_lag_loses_readings(
    secret: None, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the margin exists: a vendor that publishes late needs a window that reaches back
    further than its lag, or the late readings fall between two pulls and are never seen."""
    monkeypatch.setitem(base._REGISTRY, TightPolarbase.slug, TightPolarbase)
    w = await _world(vendor=TightPolarbase.slug, lag_seconds=600)
    await _pull(w)
    second = await _pull(w, NOW + timedelta(minutes=5))
    assert (second.status, second.written) == ("ok", 0)  # since 11:59:30; newest is 11:55
    stamps = await _stamps(owner_conn, w.devices[0])
    assert stamps[-1] == _minute(11, 50)
    assert not [t for t in stamps if t > _minute(11, 50)]  # 11:51 .. 11:55 are lost


async def test_unknown_vendor_ids_ignored(secret: None, owner_conn: AsyncConnection) -> None:
    w = await _world(vendor_devices=("room-1", "ghost-9"), our_devices=("room-1", "absent-2"))
    outcome = await _pull(w)
    assert (outcome.status, outcome.devices, outcome.written) == ("ok", 1, 60 * ROOM_KEYS)
    present, absent = w.devices
    assert len(await _stamps(owner_conn, present)) == 60
    assert await _stamps(owner_conn, absent) == []


# ---- failures --------------------------------------------------------------------------


async def test_auth_failure_recorded_and_stops_after_three(secret: None) -> None:
    w = await _world(fake_secret="the-vendor-expects-another")
    for n in (1, 2, 3):
        at = NOW + timedelta(minutes=n)
        outcome = await _pull(w, at)
        assert (outcome.status, outcome.error_class) == ("failed", "auth")
        g, i = await _gateway(w), await _integration(w)
        assert g.consecutive_pull_failures == n
        assert g.last_pull_error is not None and g.last_pull_error["class"] == "auth"
        assert g.last_pull_attempt_at == at
        assert g.last_pulled_at is None
        assert g.pull_lease_until is None
        assert i.consecutive_auth_failures == n
        assert i.status == ("auth_failed" if n == 3 else "ok")
    requests = w.faults.requests
    stopped = await _pull(w, NOW + timedelta(minutes=10))
    assert stopped.status == "skipped"
    assert w.faults.requests == requests  # no call to the vendor
    g = await _gateway(w)
    assert g.consecutive_pull_failures == 3  # skipped touches no marker
    assert g.last_pull_attempt_at == NOW + timedelta(minutes=3)


async def test_patch_integration_resumes(
    secret: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(fake_secret="rotated-at-the-vendor")
    for n in (1, 2, 3):
        await _pull(w, NOW + timedelta(minutes=n))
    assert (await _integration(w)).status == "auth_failed"
    monkeypatch.setenv("SENTREL_VENDOR_SECRET_POLAR_NEW", "rotated-at-the-vendor")
    admin = await make_user("admin@acme.example", tenant=w.tenant, role="admin")
    response = await client.patch(
        f"/api/v1/integrations/{w.integration.id}",
        json={"credentialRef": "POLAR_NEW"},
        headers=auth_headers(admin, w.tenant),
    )
    assert response.status_code == 200, response.text
    outcome = await _pull(w, NOW + timedelta(minutes=10))
    assert outcome.status == "ok"
    g, i = await _gateway(w), await _integration(w)
    assert (g.consecutive_pull_failures, g.last_pull_error) == (0, None)
    assert (i.status, i.consecutive_auth_failures) == ("ok", 0)


async def test_auth_count_reset_by_a_success(secret: None) -> None:
    w = await _world()
    async with system_session() as s:
        await s.execute(
            update(VendorIntegration)
            .where(VendorIntegration.id == w.integration.id)
            .values(consecutive_auth_failures=2)
        )
    assert (await _pull(w)).status == "ok"
    assert (await _integration(w)).consecutive_auth_failures == 0


async def test_missing_secret_is_a_config_failure() -> None:
    w = await _world()  # no SENTREL_VENDOR_SECRET_POLAR_KEY in the environment
    outcome = await _pull(w)
    assert (outcome.status, outcome.error_class) == ("failed", "config")
    assert w.faults.requests == 0
    g = await _gateway(w)
    assert g.consecutive_pull_failures == 1
    assert g.last_pull_error is not None and g.last_pull_error["class"] == "config"
    assert g.last_pull_attempt_at == NOW
    assert g.pull_lease_until is None


async def test_disabled_integration_skipped(secret: None) -> None:
    w = await _world()
    async with system_session() as s:
        await s.execute(
            update(VendorIntegration)
            .where(VendorIntegration.id == w.integration.id)
            .values(enabled=False)
        )
    assert (await _pull(w)).status == "skipped"
    g = await _gateway(w)
    assert (g.last_pull_attempt_at, g.consecutive_pull_failures) == (None, 0)


async def test_transient_failure_does_not_advance_window(
    secret: None, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    assert (await _pull(w)).status == "ok"
    w.faults.fail = lambda _: True
    t2 = NOW + timedelta(minutes=10)
    outcome = await _pull(w, t2)
    assert (outcome.status, outcome.error_class, outcome.written) == ("failed", "transient", 0)
    g = await _gateway(w)
    assert g.last_pulled_at == NOW
    assert g.last_pull_attempt_at == t2
    assert g.consecutive_pull_failures == 1
    w.faults.fail = lambda _: False
    t3 = NOW + timedelta(minutes=20)
    recovered = await _pull(w, t3)
    # since = NOW - 30 min, so the ten minutes the failed pull missed are written now.
    assert (recovered.status, recovered.written) == ("ok", 20 * ROOM_KEYS)
    g = await _gateway(w)
    assert (g.last_pulled_at, g.consecutive_pull_failures, g.last_pull_error) == (t3, 0, None)
    assert (await _stamps(owner_conn, w.devices[0]))[-1] == _minute(12, 20)


async def test_persistent_rate_limit_is_a_transient_failure(secret: None) -> None:
    w = await _world(vendor="chillnet", rate_limit_per_s=0)  # every request answers 429
    outcome = await _pull(w)
    assert (outcome.status, outcome.error_class, outcome.written) == ("failed", "transient", 0)
    assert w.faults.requests == 3  # the request and its 2 retries
    g = await _gateway(w)
    assert g.consecutive_pull_failures == 1
    assert g.last_pull_error is not None and g.last_pull_error["class"] == "transient"
    assert (g.last_pulled_at, g.pull_lease_until) == (None, None)


async def test_refused_request_is_a_permanent_failure(secret: None) -> None:
    w = await _world()
    async with system_session() as s:  # a path the vendor does not serve: 404
        await s.execute(
            update(VendorIntegration)
            .where(VendorIntegration.id == w.integration.id)
            .values(base_url=f"{BASE}/no-such-api")
        )
    outcome = await _pull(w)
    assert (outcome.status, outcome.error_class) == ("failed", "permanent")
    assert w.faults.requests == 1  # not retried
    g = await _gateway(w)
    assert g.consecutive_pull_failures == 1
    assert g.last_pull_error is not None and g.last_pull_error["class"] == "permanent"
    assert (await _integration(w)).consecutive_auth_failures == 0


async def test_failure_part_way_through_pages_writes_nothing_twice(
    secret: None, owner_conn: AsyncConnection
) -> None:
    # 2 h of history for two units: 242 rows, more than one 200-row page.
    w = await _world(vendor_devices=("room-1", "room-2"), our_devices=("room-1", "room-2"))
    w.faults.fail = lambda request: "page_token" in request.url.params
    failed = await _pull(w)
    assert (failed.status, failed.error_class, failed.written) == ("failed", "transient", 0)
    assert await _rows(owner_conn) == 0  # the first page alone was never written
    assert (await _gateway(w)).last_pulled_at is None
    w.faults.fail = lambda _: False
    ok = await _pull(w)
    assert (ok.status, ok.devices, ok.written) == ("ok", 2, 2 * 60 * ROOM_KEYS)
    assert await _rows(owner_conn) == ok.written
    again = await _pull(w)  # since = the last pull's start - 30 min
    assert (again.status, again.written, again.duplicates) == ("ok", 0, 2 * 30 * ROOM_KEYS)
    assert await _rows(owner_conn) == ok.written


async def test_database_error_on_second_device_keeps_window(
    secret: None,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world(vendor_devices=("room-1", "room-2"), our_devices=("room-1", "room-2"))
    first, second = sorted(w.devices, key=lambda d: d.id)
    real = pull.ingest_samples
    calls: list[Any] = []

    async def failing(db: Any, *, device: Device, samples: Any, now: datetime) -> Any:
        calls.append(device.id)
        if device.id == second.id:
            raise OperationalError("insert into telemetry", {}, Exception("connection reset"))
        return await real(db, device=device, samples=samples, now=now)

    monkeypatch.setattr(pull, "ingest_samples", failing)
    outcome = await _pull(w)
    assert (outcome.status, outcome.error_class) == ("failed", "database")
    assert calls == [first.id, second.id]  # sorted id order; the failing one stops the writes
    assert len(await _stamps(owner_conn, first)) == 60
    assert await _stamps(owner_conn, second) == []
    g = await _gateway(w)
    assert g.last_pulled_at is None  # the window stays where it was
    assert g.pull_lease_until is None
    assert g.last_pull_error is not None and g.last_pull_error["class"] == "database"
    monkeypatch.setattr(pull, "ingest_samples", real)
    retry = await _pull(w)
    assert (retry.status, retry.written, retry.duplicates) == (
        "ok",
        60 * ROOM_KEYS,
        60 * ROOM_KEYS,
    )


async def test_unexpected_error_is_recorded_and_lease_released(
    secret: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world()

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(pull, "ensure_months", broken)
    outcome = await _pull(w)
    assert (outcome.status, outcome.error_class) == ("failed", "unexpected")
    g = await _gateway(w)
    assert g.pull_lease_until is None
    assert g.consecutive_pull_failures == 1


async def test_unexpected_error_after_a_write_reports_what_was_written(
    secret: None, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world(vendor_devices=("room-1", "room-2"), our_devices=("room-1", "room-2"))
    _, second = sorted(w.devices, key=lambda d: d.id)
    real = pull.ingest_samples

    async def failing(db: Any, *, device: Device, samples: Any, now: datetime) -> Any:
        if device.id == second.id:
            raise RuntimeError("boom")
        return await real(db, device=device, samples=samples, now=now)

    monkeypatch.setattr(pull, "ingest_samples", failing)
    outcome = await _pull(w)
    assert (outcome.status, outcome.error_class) == ("failed", "unexpected")
    assert (outcome.devices, outcome.written) == (1, 60 * ROOM_KEYS)
    assert await _rows(owner_conn) == outcome.written


# ---- the lease -------------------------------------------------------------------------


async def test_record_keeps_a_lease_another_pull_took(
    secret: None, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull that overran its lease records its markers but leaves the new holder's lease."""
    w = await _world()
    theirs = NOW + timedelta(minutes=9)
    real = pull._write

    async def overrun(*args: Any, **kwargs: Any) -> None:
        await real(*args, **kwargs)
        await owner_conn.execute(
            text("update gateways set pull_lease_until = :t where id = :g"),
            {"t": theirs, "g": w.gateway.id},
        )

    monkeypatch.setattr(pull, "_write", overrun)
    assert (await _pull(w)).status == "ok"
    g = await _gateway(w)
    assert g.last_pulled_at == NOW
    assert g.pull_lease_until == theirs


async def test_cancelled_pull_releases_its_lease(
    secret: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world()
    started = asyncio.Event()

    async def hang(*_: Any, **__: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(pull, "_write", hang)
    task = asyncio.create_task(_pull(w))
    await started.wait()
    assert (await _gateway(w)).pull_lease_until == NOW + pull.LEASE
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    g = await _gateway(w)
    assert g.pull_lease_until is None
    assert g.consecutive_pull_failures == 0  # nothing was recorded


async def test_failed_record_still_releases_the_lease(
    secret: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await _world()

    async def broken(*_: Any, **__: Any) -> None:
        raise OperationalError("update gateways", {}, Exception("connection reset"))

    monkeypatch.setattr(pull, "_record_ok", broken)
    with pytest.raises(OperationalError):
        await _pull(w)
    assert (await _gateway(w)).pull_lease_until is None


class GatedPolarbase(PolarbaseAdapter):
    slug = "polarbase-gated"
    gate: asyncio.Event

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        await asyncio.wait_for(self.gate.wait(), 10)
        return await super().fetch(vendor_device_ids, since)


async def test_concurrent_pulls_one_skipped(secret: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lease holder waits inside its fetch until the other pull has returned, so the other
    can only have been skipped because the lease was held."""
    gate = asyncio.Event()
    monkeypatch.setattr(GatedPolarbase, "gate", gate, raising=False)
    monkeypatch.setitem(base._REGISTRY, GatedPolarbase.slug, GatedPolarbase)
    w = await _world(vendor=GatedPolarbase.slug)

    async def one() -> pull.PullOutcome:
        outcome = await _pull(w)
        if outcome.status == "skipped":
            gate.set()
        return outcome

    outcomes = await asyncio.gather(one(), one())
    assert sorted(o.status for o in outcomes) == ["ok", "skipped"]
    assert (await _gateway(w)).pull_lease_until is None
    ok = next(o for o in outcomes if o.status == "ok")
    assert ok.written == 60 * ROOM_KEYS  # exactly one pull's rows


async def test_expired_lease_is_reclaimed(secret: None, owner_conn: AsyncConnection) -> None:
    w = await _world()
    held = NOW + timedelta(minutes=2)
    await owner_conn.execute(
        text("update gateways set pull_lease_until = :t where id = :g"),
        {"t": held, "g": w.gateway.id},
    )
    assert (await _pull(w)).status == "skipped"
    assert (await _gateway(w)).last_pull_attempt_at is None
    reclaimed = await _pull(w, held)  # a lease that ran out is free again
    assert reclaimed.status == "ok"
    g = await _gateway(w)
    assert (g.last_pull_attempt_at, g.pull_lease_until) == (held, None)


# Every open transaction holds an ExclusiveLock on its own virtual transaction id, and
# pg_locks (unlike pg_stat_activity's xact_start) is visible across roles. So this counts the
# transactions open on backends of the app role, whoever looks.
APP_TRANSACTIONS = text(
    "select count(*) from pg_locks l join pg_stat_activity a on a.pid = l.pid "
    "where l.locktype = 'virtualxid' and l.granted and a.usename = 'sentrel_app'"
)


class WatchedPolarbase(PolarbaseAdapter):
    """Checks, from another connection, the database state while the fetch runs."""

    slug = "polarbase-watched"
    engine: AsyncEngine
    seen: dict[str, Any]

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        async with self.engine.connect() as conn:
            await conn.execute(text("select set_config('app.scope', 'system', false)"))
            # 1. No backend of the app role is inside a transaction.
            self.seen["app_transactions"] = await conn.scalar(APP_TRANSACTIONS)
            # 2. The claim committed: another connection sees the lease.
            self.seen["lease"] = await conn.scalar(text("select pull_lease_until from gateways"))
            # 3. Nobody holds a lock on the gateway row: NOWAIT fails at once if anyone does.
            await conn.execute(text("select id from gateways for update nowait"))
            self.seen["checked"] = True
        return await super().fetch(vendor_device_ids, since)


async def test_no_transaction_open_during_fetch(
    secret: None,
    owner_engine: AsyncEngine,
    app_engine: AsyncEngine,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The probe sees an app-role transaction when there is one (so a 0 below means something).
    async with app_engine.begin() as busy:
        await busy.execute(text("select 1"))
        assert await owner_conn.scalar(APP_TRANSACTIONS) == 1
    assert await owner_conn.scalar(APP_TRANSACTIONS) == 0

    seen: dict[str, Any] = {}
    monkeypatch.setattr(WatchedPolarbase, "engine", owner_engine, raising=False)
    monkeypatch.setattr(WatchedPolarbase, "seen", seen, raising=False)
    monkeypatch.setitem(base._REGISTRY, WatchedPolarbase.slug, WatchedPolarbase)
    w = await _world(vendor=WatchedPolarbase.slug)
    outcome = await _pull(w)
    assert outcome.status == "ok"
    assert seen == {"app_transactions": 0, "lease": NOW + pull.LEASE, "checked": True}


# ---- alarms ----------------------------------------------------------------------------


async def test_pulled_reading_raises_threshold_alarm(secret: None) -> None:
    # The fake room reads about 3 C (never below 0.7 C).
    too_warm = {"key": "too_warm", "condition": "air.temperature > 0", "severity": "major"}
    w = await _world(rules=[too_warm])
    assert (await _pull(w)).status == "ok"
    async with system_session() as s:
        alarms = (await s.scalars(select(Alarm))).all()
    assert [(a.device_id, a.rule_key, a.status) for a in alarms] == [
        (w.devices[0].id, "threshold:too_warm", "active")
    ]


# ---- sanitised errors ------------------------------------------------------------------


class LeakyAdapter(PolarbaseAdapter):
    slug = "polarbase-leaky"

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        raise RuntimeError(f"GET {self.base_url}/v2?key={self.secret} failed: ECONNRESET")


async def test_error_message_sanitised(secret: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(base._REGISTRY, LeakyAdapter.slug, LeakyAdapter)
    leaky = await _world(vendor=LeakyAdapter.slug)
    assert (await _pull(leaky)).error_class == "unexpected"
    down = await _world(slug="borealis")
    down.faults.fail = lambda _: True
    assert (await _pull(down)).error_class == "transient"
    for w in (leaky, down):
        error = (await _gateway(w)).last_pull_error
        assert error is not None
        assert set(error) == {"class", "message", "at"}
        assert error["at"] == NOW.isoformat()
        assert error["message"] == pull.MESSAGES[error["class"]]
        for leak in ("http", "vendor.test", SECRET, "ECONNRESET", "503", "RuntimeError"):
            assert leak not in error["message"]
    assert len(set(pull.MESSAGES.values())) == len(pull.MESSAGES) == 6


# ---- pull_due and the route ------------------------------------------------------------


async def test_pull_due_respects_interval_and_budget(
    secret: None, owner_conn: AsyncConnection
) -> None:
    w = await _world(vendor_devices=("room-1", "room-2"))  # pull interval 300 s
    site = await make_site(w.tenant, "depot-south")
    second = await make_gateway(site, "Gateway 2", kind="vendor_cloud", integration=w.integration)
    device_type = await make_device_type(w.tenant, "Room sensor 2")
    await make_device(await make_zone(site), device_type, "room-2", "Room 2", gateway=second)
    resting = await make_integration(
        w.tenant, "Cloud 2", vendor="polarbase", base_url=BASE, credential_ref=REF
    )
    await make_gateway(site, "Gateway 3", kind="vendor_cloud", integration=resting)
    await owner_conn.execute(
        text("update vendor_integrations set last_run_at = :t where id = :i"),
        {"t": NOW - timedelta(seconds=294), "i": resting.id},  # 6 s short: not due
    )
    elapsed = [0.0]
    w.faults.on_request = lambda: elapsed.__setitem__(0, elapsed[0] + 200)  # each fetch: 200 s

    counts = await pull.pull_due(NOW, http=w.http, clock=lambda: elapsed[0])
    # Gateway 1 started at 0 s; gateway 2 would start at 200 s, past the 120 s budget.
    assert counts == pull.PullRunCounts(
        tenants=1,
        integrations=1,
        gateways=2,
        ok=1,
        failed=0,
        skipped=1,
        errored=0,
        written=60 * ROOM_KEYS,
        duplicates=0,
        dropped=0,
    )
    pulled = sorted([w.gateway.id, second.id])[0]
    async with system_session() as s:
        attempts = dict((await s.execute(select(Gateway.id, Gateway.last_pull_attempt_at))).all())
        runs = dict(
            (await s.execute(select(VendorIntegration.id, VendorIntegration.last_run_at))).all()
        )
    assert [g for g, at in attempts.items() if at is not None] == [pulled]
    assert runs[w.integration.id] == NOW

    soon = await pull.pull_due(NOW + timedelta(seconds=294), http=w.http, clock=lambda: 0.0)
    assert (soon.integrations, soon.gateways) == (1, 1)  # only "Cloud 2" is due now
    due = await pull.pull_due(NOW + timedelta(seconds=300), http=w.http, clock=lambda: 0.0)
    assert (due.integrations, due.gateways, due.ok) == (1, 2, 2)


async def test_pull_due_starts_with_gateways_a_budget_left_and_stamps_real_time(
    secret: None,
) -> None:
    w = await _world(vendor_devices=("room-1", "room-2"))  # pull interval 300 s
    site = await make_site(w.tenant, "depot-south")
    second = await make_gateway(site, "Gateway 2", kind="vendor_cloud", integration=w.integration)
    device_type = await make_device_type(w.tenant, "Room sensor 2")
    await make_device(await make_zone(site), device_type, "room-2", "Room 2", gateway=second)
    first_id, second_id = sorted([w.gateway.id, second.id])
    elapsed = [0.0]
    w.faults.on_request = lambda: elapsed.__setitem__(0, elapsed[0] + 150)

    async def attempts() -> dict[UUID, datetime | None]:
        async with system_session() as s:
            rows = await s.execute(select(Gateway.id, Gateway.last_pull_attempt_at))
            return {gid: at for gid, at in rows.all()}

    await pull.pull_due(NOW, http=w.http, clock=lambda: elapsed[0])
    assert (await attempts()) == {first_id: NOW, second_id: None}  # the budget cut it short

    later = NOW + timedelta(seconds=300)
    elapsed[0] = 0.0
    # Each pull reads two pages: 50 s a request puts the second pull 100 s in.
    w.faults.on_request = lambda: elapsed.__setitem__(0, elapsed[0] + 50)
    await pull.pull_due(later, http=w.http, clock=lambda: elapsed[0])
    # The one left out goes first; the other starts 100 s in and is stamped with that time.
    assert (await attempts()) == {second_id: later, first_id: later + timedelta(seconds=100)}


async def test_pull_due_tolerates_an_early_tick(secret: None, owner_conn: AsyncConnection) -> None:
    """Due when last run + interval <= now + 5 s: a tick a few seconds early (the sweep runs
    first) does not push the pull to the next tick."""
    w = await _world()  # pull interval 300 s
    for early, due in ((6, False), (4, True)):
        await owner_conn.execute(
            text("update vendor_integrations set last_run_at = :t where id = :i"),
            {"t": NOW - timedelta(seconds=300 - early), "i": w.integration.id},
        )
        counts = await pull.pull_due(NOW, http=w.http, clock=lambda: 0.0)
        assert counts.integrations == (1 if due else 0), early
    assert pull.DUE_TOLERANCE == timedelta(seconds=5)


SCHEDULER = {"Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"}


async def test_pull_route_requires_scheduler_secret(client: httpx.AsyncClient) -> None:
    url = "/internal/vendors/pull"
    assert (await client.post(url)).status_code == 401
    wrong = await client.post(url, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthenticated"
    ok = await client.post(url, headers=SCHEDULER)
    assert ok.status_code == 200, ok.text
    assert ok.json() == {
        "tenants": 0,
        "integrations": 0,
        "gateways": 0,
        "ok": 0,
        "failed": 0,
        "skipped": 0,
        "errored": 0,
        "written": 0,
        "duplicates": 0,
        "dropped": 0,
    }


def test_both_adapters_registered_by_the_app() -> None:
    """In a fresh interpreter (this one has imported every adapter already), importing the
    app is enough to register both adapters."""
    code = "import sentrel.main; from sentrel.vendors.base import REGISTRY; print(sorted(REGISTRY))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "['chillnet', 'polarbase']"


async def test_scheduler_runs_five_jobs(app: ASGIApp) -> None:
    """The pull is a third job on its own interval, after maintenance and the sweep.
    The events job follows the tick (a fifth), here every 100 s."""
    calls: list[tuple[str, float]] = []
    now = [1000.0]

    class Stop(Exception):
        pass

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, now[0] - 1000.0))
        return httpx.Response(200, json={})

    async def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] - 1000.0 > 130:
            raise Stop

    settings: Settings = app.app.state.settings  # type: ignore[attr-defined]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(Stop):
            await scheduler.run(
                settings,
                maintenance_interval_s=1000,
                sweep_interval_s=60,
                pull_interval_s=45,
                tick_interval_s=1000,
                events_interval_s=100,
                client=http,
                sleep=sleep,
                clock=lambda: now[0],
            )
    assert calls == [
        ("/internal/maintenance/partitions", 0),
        ("/internal/alarms/sweep", 0),
        ("/internal/vendors/pull", 0),
        ("/internal/control/tick", 0),
        ("/internal/vendors/events", 0),
        ("/internal/vendors/pull", 45),
        ("/internal/alarms/sweep", 60),
        ("/internal/vendors/pull", 90),
        ("/internal/vendors/events", 100),
        ("/internal/alarms/sweep", 120),
    ]
