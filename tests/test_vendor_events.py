"""The scheduled vendor event pull: door events from the fake chillnet cloud, stored once.

The worlds are the telemetry pull's (``tests/test_vendor_pull.py``): the fake cloud runs
in-process through ``httpx.ASGITransport`` and its clock follows the test's ``NOW``.
"""

import logging
import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.db.session import system_session
from sentrel.devices.models import Gateway
from sentrel.fakevendors.data import HISTORY_SECONDS, SLOT_SECONDS, FakeDevice, readings_at
from sentrel.rotation import rotated
from sentrel.scheduler import DEFAULT_EVENTS_INTERVAL_S, EVENTS_CADENCE_MINUTES
from sentrel.vendors import base, events
from sentrel.vendors.base import VendorEvent
from sentrel.vendors.chillnet import ChillnetAdapter
from sentrel.vendors.models import VendorIntegration
from tests.conftest import TEST_SCHEDULER_SECRET
from tests.factories import make_device, make_device_type, make_gateway, make_site, make_zone
from tests.test_vendor_pull import APP_TRANSACTIONS, NOW, REF, SECRET, World, _world

SCHEDULER = {"Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"}


@pytest.fixture
def secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"SENTREL_VENDOR_SECRET_{REF}", SECRET)


def _expected_door_events(vendor_id: str, at: datetime) -> list[tuple[str, datetime]]:
    """The door transitions of the fake room over its two hours of history, worked out
    straight from the seeded readings."""
    device = FakeDevice(vendor_id=vendor_id, kind="room")
    start = math.ceil((at.timestamp() - HISTORY_SECONDS) / SLOT_SECONDS)
    end = math.floor(at.timestamp() / SLOT_SECONDS)

    def is_open(slot: int) -> bool:
        t = datetime.fromtimestamp(slot * SLOT_SECONDS, UTC)
        return bool(readings_at(device, t, seed=0)["door_open"])

    return [
        (
            "door.opened" if is_open(slot) else "door.closed",
            datetime.fromtimestamp(slot * SLOT_SECONDS, UTC),
        )
        for slot in range(start, end + 1)
        if is_open(slot) != is_open(slot - 1)
    ]


async def _stored(conn: AsyncConnection) -> list[tuple[str, datetime, dict[str, Any], str]]:
    rows = await conn.execute(text("select type, ts, body, source from events order by ts, type"))
    return [(r.type, r.ts, r.body, r.source) for r in rows]


async def _markers(w: World) -> tuple[Any, ...]:
    async with system_session() as s:
        g = (await s.scalars(select(Gateway).where(Gateway.id == w.gateway.id))).one()
        i = (
            await s.scalars(
                select(VendorIntegration).where(VendorIntegration.id == w.integration.id)
            )
        ).one()
    return (
        g.pull_lease_until,
        g.last_pull_attempt_at,
        g.last_pulled_at,
        g.consecutive_pull_failures,
        g.last_pull_error,
        i.last_run_at,
        i.consecutive_auth_failures,
        i.status,
    )


async def _set_markers(conn: AsyncConnection, w: World) -> None:
    """Give every marker the event pull must leave alone a value it would visibly change."""
    await conn.execute(
        text(
            "update gateways set pull_lease_until = :lease, last_pull_attempt_at = :t, "
            "last_pulled_at = :t, consecutive_pull_failures = 2, "
            'last_pull_error = \'{"class": "transient"}\' where id = :g'
        ),
        {"lease": NOW + timedelta(minutes=2), "t": NOW - timedelta(minutes=9), "g": w.gateway.id},
    )
    await conn.execute(
        text(
            "update vendor_integrations set last_run_at = :t, consecutive_auth_failures = 1 "
            "where id = :i"
        ),
        {"t": NOW - timedelta(minutes=3), "i": w.integration.id},
    )


async def _pull(w: World) -> events.EventPullCounts:
    return await events.pull_events_due(w.clock.at, http=w.http)


async def test_event_pull_stores_door_events(secret: None, owner_conn: AsyncConnection) -> None:
    w = await _world(vendor="chillnet")
    await _set_markers(owner_conn, w)
    before = await _markers(w)
    expected = _expected_door_events("room-1", NOW)
    assert {t for t, _ in expected} == {"door.opened", "door.closed"}  # the data has both

    counts = await _pull(w)

    assert counts == events.EventPullCounts(
        tenants=1, integrations=1, gateways=1, inserted=len(expected)
    )
    stored = await _stored(owner_conn)
    assert [(t, ts) for t, ts, _, _ in stored] == sorted(expected, key=lambda e: (e[1], e[0]))
    assert {src for *_, src in stored} == {"vendor"}
    for type_, _, body, _ in stored:
        if type_ == "door.opened":
            assert body == {}
        else:
            assert isinstance(body["durationS"], int) and body["durationS"] >= SLOT_SECONDS
    assert await _markers(w) == before  # no lease, no pull marker, no run or auth counter


async def test_rescan_window_stores_nothing_twice(
    secret: None, owner_conn: AsyncConnection
) -> None:
    w = await _world(vendor="chillnet")
    first = await _pull(w)
    assert first.inserted > 0
    rows = await _stored(owner_conn)
    again = await _pull(w)  # the same window, read again
    assert (again.inserted, again.ignored) == (0, first.inserted)
    assert await _stored(owner_conn) == rows
    # A little later the window has moved on: only the new transitions are added.
    w.clock.at = NOW + timedelta(hours=1)
    later = await _pull(w)
    total = len(await _stored(owner_conn))
    assert total == len(
        {e for e in _expected_door_events("room-1", w.clock.at)} | {(t, ts) for t, ts, _, _ in rows}
    )
    assert later.inserted == total - len(rows)


async def test_vendor_error_ingests_nothing_and_leaves_pull_markers(
    secret: None, owner_conn: AsyncConnection
) -> None:
    w = await _world(
        vendor="chillnet", vendor_devices=("room-1", "room-2"), our_devices=("room-1", "room-2")
    )
    await _set_markers(owner_conn, w)
    before = await _markers(w)
    # The second device's request fails; the first device's events must not be kept.
    w.faults.fail = lambda request: "/room-2/" in request.url.path
    counts = await _pull(w)
    assert counts == events.EventPullCounts(tenants=1, integrations=1, gateways=1, failed=1)
    assert await _stored(owner_conn) == []
    assert await _markers(w) == before


async def test_read_only_adapter_skipped(secret: None, owner_conn: AsyncConnection) -> None:
    w = await _world(vendor="polarbase")
    counts = await _pull(w)
    assert counts == events.EventPullCounts(tenants=1)
    assert w.faults.requests == 0
    assert await _stored(owner_conn) == []


@pytest.mark.parametrize("table", ["sites", "zones"])
async def test_device_in_deleted_site_or_zone_gets_no_events(
    secret: None, owner_conn: AsyncConnection, table: str
) -> None:
    w = await _world(vendor="chillnet")
    if table == "zones":
        await owner_conn.execute(
            text("update zones set deleted_at = now() where id = (select zone_id from devices)")
        )
    else:
        await owner_conn.execute(
            text(
                "update sites set deleted_at = now() where id = "
                "(select site_id from zones where id = (select zone_id from devices))"
            )
        )
    counts = await _pull(w)
    assert counts.inserted == 0 and counts.skipped > 0
    assert await _stored(owner_conn) == []


class GhostChillnet(ChillnetAdapter):
    """Also reports an event for a device the gateway does not have."""

    slug = "chillnet-ghost"

    async def fetch_events(
        self, vendor_device_ids: Sequence[str], since: datetime
    ) -> list[VendorEvent]:
        real = await super().fetch_events(vendor_device_ids, since)
        ghost = VendorEvent("ghost-9", "door.opened", NOW - timedelta(minutes=5), {})
        return [*real, ghost]


async def test_unknown_vendor_device_skipped(
    secret: None, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(base._REGISTRY, GhostChillnet.slug, GhostChillnet)
    w = await _world(vendor=GhostChillnet.slug)
    expected = _expected_door_events("room-1", NOW)
    counts = await _pull(w)
    assert (counts.skipped, counts.inserted, counts.failed) == (1, len(expected), 0)
    assert len(await _stored(owner_conn)) == len(expected)


class WatchedChillnet(ChillnetAdapter):
    """Checks, from another connection, that no app transaction is open while it fetches."""

    slug = "chillnet-watched"
    engine: AsyncEngine
    seen: list[Any]

    async def fetch_events(
        self, vendor_device_ids: Sequence[str], since: datetime
    ) -> list[VendorEvent]:
        async with self.engine.connect() as conn:
            await conn.execute(text("select set_config('app.scope', 'system', false)"))
            self.seen.append(await conn.scalar(APP_TRANSACTIONS))
        return await super().fetch_events(vendor_device_ids, since)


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
    seen: list[Any] = []
    monkeypatch.setattr(WatchedChillnet, "engine", owner_engine, raising=False)
    monkeypatch.setattr(WatchedChillnet, "seen", seen, raising=False)
    monkeypatch.setitem(base._REGISTRY, WatchedChillnet.slug, WatchedChillnet)
    w = await _world(vendor=WatchedChillnet.slug)
    counts = await _pull(w)
    assert counts.failed == 0 and counts.inserted > 0
    assert seen == [0]


async def test_events_route_requires_scheduler_secret(client: httpx.AsyncClient) -> None:
    url = "/internal/vendors/events"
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
        "inserted": 0,
        "ignored": 0,
        "dropped": 0,
        "skipped": 0,
        "failed": 0,
        "unstarted": 0,
    }


async def _two_gateways(tenant_slug: str = "acme") -> tuple[World, Gateway]:
    """A chillnet world whose integration has a second gateway with device room-2."""
    w = await _world(
        vendor="chillnet",
        vendor_devices=("room-1", "room-2"),
        our_devices=("room-1",),
        slug=tenant_slug,
    )
    site = await make_site(w.tenant, "depot-south")
    second = await make_gateway(site, "Gateway 2", kind="vendor_cloud", integration=w.integration)
    device_type = await make_device_type(w.tenant, "Room sensor 2")
    await make_device(await make_zone(site), device_type, "room-2", "Room 2", gateway=second)
    return w, second


def _fetched_devices(w: World) -> list[str]:
    seen: list[str] = []

    def record(request: httpx.Request) -> bool:
        seen.extend(d for d in ("room-1", "room-2") if f"/{d}/" in request.url.path)
        return False

    w.faults.fail = record
    return seen


async def test_event_pull_budget(secret: None, owner_conn: AsyncConnection) -> None:
    """A gateway not started within the budget is counted ``unstarted``; nothing of it is
    read. The next run reads it (the window re-reads the last six hours anyway)."""
    w, second = await _two_gateways()
    elapsed = [0.0]
    w.faults.on_request = lambda: elapsed.__setitem__(0, elapsed[0] + 200)  # each fetch: 200 s
    ordered = sorted([(w.gateway.id, "room-1"), (second.id, "room-2")])
    [(_, started), _] = rotated(ordered, NOW, EVENTS_CADENCE_MINUTES)

    counts = await events.pull_events_due(NOW, http=w.http, clock=lambda: elapsed[0])
    assert counts == events.EventPullCounts(
        tenants=1,
        integrations=1,
        gateways=2,
        inserted=len(_expected_door_events(started, NOW)),
        unstarted=1,
    )
    assert w.faults.requests == 1

    again = await events.pull_events_due(NOW, http=w.http, clock=lambda: 0.0)
    assert again.unstarted == 0 and again.failed == 0
    assert len(await _stored(owner_conn)) == len(_expected_door_events("room-1", NOW)) + len(
        _expected_door_events("room-2", NOW)
    )


async def test_event_pull_budget_breach_between_tenants_counts_and_warns(
    secret: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The budget runs out after the first tenant's gateway: the other tenant's gateway is
    still listed and counted ``unstarted``, and one warning gives the count."""
    first = await _world(vendor="chillnet", slug="acme")
    other = await _world(vendor="chillnet", slug="zeta")
    # One fake cloud answers both (the same base URL); both tenants' devices are room-1.
    elapsed = [0.0]
    first.faults.on_request = lambda: elapsed.__setitem__(0, elapsed[0] + 200)
    with caplog.at_level(logging.WARNING, logger="sentrel.vendors.events"):
        counts = await events.pull_events_due(NOW, http=first.http, clock=lambda: elapsed[0])
    assert counts == events.EventPullCounts(
        tenants=2,
        integrations=2,
        gateways=2,
        inserted=len(_expected_door_events("room-1", NOW)),
        unstarted=1,
    )
    [warning] = [r for r in caplog.records if r.name == "sentrel.vendors.events"]
    assert warning.levelno == logging.WARNING
    assert "1 gateways unstarted" in warning.getMessage()
    for named in (first.tenant.id, other.tenant.id, first.gateway.id, other.gateway.id):
        assert str(named) not in warning.getMessage()


async def test_event_pull_rotates_so_slow_early_gateways_cannot_starve_later_ones(
    secret: None,
) -> None:
    """With a budget that fits one gateway, two runs one cadence (5 min) apart reach different
    ones."""
    w, _ = await _two_gateways()
    elapsed = [0.0]
    w.faults.on_request = lambda: elapsed.__setitem__(0, elapsed[0] + 200)
    reached = []
    for at in (NOW, NOW + timedelta(minutes=EVENTS_CADENCE_MINUTES)):
        seen = _fetched_devices(w)
        elapsed[0] = 0.0
        w.clock.at = at
        counts = await events.pull_events_due(at, http=w.http, clock=lambda: elapsed[0])
        assert counts.unstarted == 1
        reached.append(seen)
    assert len(reached[0]) == len(reached[1]) == 1
    assert reached[0] != reached[1]


@pytest.mark.parametrize("n", [5, 10])
def test_rotation_moves_on_every_event_run_when_n_is_a_multiple_of_five(n: int) -> None:
    """Runs come every 5 minutes; with ``minute mod N`` and N a multiple of 5 every run would
    start at the same gateway. Counting in cadences, consecutive runs start at different ones,
    and N consecutive runs start at every one."""
    assert DEFAULT_EVENTS_INTERVAL_S == EVENTS_CADENCE_MINUTES * 60  # one cadence, not two
    gateways = list(range(n))
    starts = [
        rotated(
            gateways, NOW + timedelta(minutes=EVENTS_CADENCE_MINUTES * k), EVENTS_CADENCE_MINUTES
        )[0]
        for k in range(n)
    ]
    assert all(a != b for a, b in zip(starts, starts[1:], strict=False))
    assert sorted(starts) == gateways
