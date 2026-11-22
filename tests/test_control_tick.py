"""The schedule tick: zone profiles applied as ordinary commands, once per boundary.

A fake broker sender records every target it is handed; the vendor path goes through the
in-process fake chillnet cloud, with a counting transport in front of it.
"""

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text, update
from starlette.types import ASGIApp

from sentrel.catalogue.models import DeviceType
from sentrel.control import commands
from sentrel.control.commands import UserIssuer, issue_command
from sentrel.control.dispatch import Senders, SendTarget, VendorSender, command_http
from sentrel.control.models import Command, ControlProfile, ZoneSchedule
from sentrel.control.tick import TickCounts, _apply, _schedules, run_tick
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.fakevendors import chillnet as fake_chillnet
from sentrel.fakevendors.data import FakeConfig, FakeDevice
from sentrel.hierarchy.models import Site, Zone
from sentrel.rotation import rotated
from sentrel.tenancy.models import Tenant
from tests.conftest import TEST_SCHEDULER_SECRET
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

DAY = datetime(2026, 11, 21, tzinfo=UTC)  # the site's zone is UTC, so local is UTC
BASE = "http://chillnet.test"
SECRET = "chill-secret"
REF = "CHILL_KEY"
COMMANDS: list[dict[str, Any]] = [
    {
        "name": "set_setpoint",
        "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}],
    },
    {"name": "start_defrost"},
]
FRIDGE_CHANNELS: list[dict[str, object]] = [
    {"key": "control.setpoint", "dataType": "number", "unit": "°C"},
    {"key": "evaporator.temperature", "dataType": "number", "unit": "°C"},
    {"key": "compressor.running", "dataType": "boolean"},
    {"key": "defrost.active", "dataType": "boolean"},
]
STEPS: list[dict[str, Any]] = [
    {"at": "06:00", "command": "set_setpoint", "params": {"value": -18}},
    {"at": "12:00", "command": "start_defrost", "params": {}},
    {"at": "22:00", "command": "set_setpoint", "params": {"value": -10}},
]


def at(hour: int, minute: int = 0, *, days: int = 0) -> datetime:
    return DAY + timedelta(days=days, hours=hour, minutes=minute)


class FakeBroker:
    def __init__(self) -> None:
        self.targets: list[SendTarget] = []

    async def send(self, target: SendTarget) -> str | None:
        self.targets.append(target)
        return None


@dataclass
class World:
    tenant: Tenant
    site: Site
    zone: Zone
    device_type: DeviceType
    devices: list[Device]
    schedule: ZoneSchedule
    broker: FakeBroker
    senders: Senders

    def sent(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [(t.external_id, t.name, dict(t.params)) for t in self.broker.targets]


async def _typed(tenant: Tenant, name: str = "Fridge controller") -> DeviceType:
    device_type = await make_device_type(tenant, name, FRIDGE_CHANNELS)
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS), "id": device_type.id},
        )
    return device_type


async def _set_lock(site: Site, locked: bool) -> None:
    async with system_session() as s:
        await s.execute(
            text("update sites set write_locked = :l where id = :id"), {"l": locked, "id": site.id}
        )


async def _schedule(
    zone: Zone, device_type: DeviceType, steps: list[dict[str, Any]], *, enabled: bool = True
) -> ZoneSchedule:
    async with system_session() as s:
        profile = ControlProfile(
            tenant_id=zone.tenant_id,
            name=f"Plan {uuid.uuid4().hex[:8]}",
            device_type_id=device_type.id,
            steps=steps,
        )
        s.add(profile)
        await s.flush()
        schedule = ZoneSchedule(
            tenant_id=zone.tenant_id, zone_id=zone.id, profile_id=profile.id, enabled=enabled
        )
        s.add(schedule)
    return schedule


async def _world(*, devices: int = 2, steps: list[dict[str, Any]] = STEPS) -> World:
    tenant = await make_tenant("acme")
    site = await make_site(tenant, timezone="UTC")
    await _set_lock(site, False)
    zone = await make_zone(site)
    device_type = await _typed(tenant)
    made = [
        await make_device(zone, device_type, f"fridge-{i}", f"Fridge {i}") for i in range(devices)
    ]
    schedule = await _schedule(zone, device_type, steps)
    broker = FakeBroker()
    senders = Senders(broker=broker, vendor=FakeBroker())  # no vendor device by default
    return World(tenant, site, zone, device_type, made, schedule, broker, senders)


def _ids_sorted(devices: list[Device]) -> list[str]:
    return [d.external_id for d in sorted(devices, key=lambda d: d.id)]


async def _commands() -> list[Command]:
    async with system_session() as s:
        return list((await s.scalars(select(Command).order_by(Command.created_at))).all())


async def _last_boundary(schedule: ZoneSchedule) -> datetime | None:
    async with system_session() as s:
        return await s.scalar(
            select(ZoneSchedule.last_boundary_at).where(ZoneSchedule.id == schedule.id)
        )


class Counting(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.posts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posts += 1
        return await self.inner.handle_async_request(request)


async def test_first_tick_fires_current_step_once_then_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broker device and a vendor (fake chillnet) device in the same zone, both commanded."""
    monkeypatch.setenv(f"SENTREL_VENDOR_SECRET_{REF}", SECRET)
    w = await _world(devices=1)
    fake = fake_chillnet.create_app(
        FakeConfig(secret=SECRET, devices=[FakeDevice(vendor_id="cloud-fridge", kind="fridge")]),
        clock=lambda: at(6, 30),
        monotonic=lambda: 0.0,
    )
    cloud = Counting(httpx.ASGITransport(app=fake))
    integration = await make_integration(
        w.tenant, vendor="chillnet", base_url=BASE, credential_ref=REF
    )
    gateway = await make_gateway(w.site, kind="vendor_cloud", integration=integration)
    vendor_device = await make_device(
        w.zone, w.device_type, "cloud-fridge", "Cloud fridge", gateway=gateway
    )
    async with httpx.AsyncClient(transport=cloud, base_url=BASE) as client:
        senders = Senders(broker=w.broker, vendor=VendorSender(command_http(client)))
        first = await run_tick(at(6, 30), senders=senders)
        again = await run_tick(at(6, 31), senders=senders)
        later = await run_tick(at(11, 59), senders=senders)

    assert first == TickCounts(
        tenants=1, schedules=1, fired=1, locked=0, commands=2, dispatched=2, rejected=0
    )
    assert w.sent() == [("fridge-0", "set_setpoint", {"value": -18})]
    assert cloud.posts == 1
    rows = await _commands()
    assert {r.device_id for r in rows} == {w.devices[0].id, vendor_device.id}
    assert all(r.status == "dispatched" and r.schedule_id == w.schedule.id for r in rows)
    assert all(r.issued_by_user_id is None and r.issued_by_principal_id is None for r in rows)
    assert await _last_boundary(w.schedule) == at(6, 0)

    idle = TickCounts(tenants=1, schedules=1)
    assert again == idle and later == idle
    assert len(w.broker.targets) == 1 and cloud.posts == 1
    assert len(await _commands()) == 2


async def test_next_boundary_fires_next_step() -> None:
    w = await _world()
    await run_tick(at(6, 30), senders=w.senders)
    noon = await run_tick(at(12, 0), senders=w.senders)
    night = await run_tick(at(22, 1), senders=w.senders)
    assert noon.fired == 1 and noon.dispatched == 2
    assert night.fired == 1 and night.dispatched == 2
    ids = _ids_sorted(w.devices)
    assert w.sent() == (
        [(i, "set_setpoint", {"value": -18}) for i in ids]
        + [(i, "start_defrost", {}) for i in ids]
        + [(i, "set_setpoint", {"value": -10}) for i in ids]
    )
    assert await _last_boundary(w.schedule) == at(22, 0)


async def test_downtime_fires_only_latest_boundary_once() -> None:
    w = await _world(devices=1)
    await run_tick(at(6, 30), senders=w.senders)
    # Down from 06:31 until 03:00 the next day: 12:00 and 22:00 were missed.
    after = await run_tick(at(3, 0, days=1), senders=w.senders)
    again = await run_tick(at(3, 1, days=1), senders=w.senders)
    assert after.fired == 1 and after.commands == 1
    assert again.fired == 0 and again.commands == 0
    assert w.sent() == [
        ("fridge-0", "set_setpoint", {"value": -18}),
        ("fridge-0", "set_setpoint", {"value": -10}),  # only the latest, 22:00
    ]
    assert await _last_boundary(w.schedule) == at(22, 0)


async def test_concurrent_ticks_fire_once() -> None:
    w = await _world()
    results = await asyncio.gather(*(run_tick(at(6, 30), senders=w.senders) for _ in range(3)))
    assert sum(r.fired for r in results) == 1
    assert sum(r.commands for r in results) == 2
    assert len(w.broker.targets) == 2
    assert len(await _commands()) == 2


async def test_a_slow_tick_for_an_older_boundary_claims_and_sends_nothing() -> None:
    w = await _world(devices=1)
    await run_tick(at(12, 30), senders=w.senders)  # stores the 12:00 boundary
    stale = await run_tick(at(6, 30), senders=w.senders)  # an overlapping tick, an older now
    assert stale.fired == 0 and stale.commands == 0
    assert await _last_boundary(w.schedule) == at(12, 0)
    assert w.sent() == [("fridge-0", "start_defrost", {})]
    # The schedule still moves forward afterwards.
    night = await run_tick(at(22, 1), senders=w.senders)
    assert night.fired == 1 and await _last_boundary(w.schedule) == at(22, 0)


async def test_consecutive_ticks_fire_each_boundary_exactly_once() -> None:
    w = await _world(devices=1)
    fired = [
        (await run_tick(now, senders=w.senders)).fired
        for now in (at(6, 30), at(6, 31), at(12, 0), at(12, 1), at(22, 1), at(22, 2))
    ]
    assert fired == [1, 0, 1, 0, 1, 0]


async def test_locked_site_claims_boundary_sends_nothing_and_unlock_sends_nothing() -> None:
    w = await _world()
    await _set_lock(w.site, True)
    locked = await run_tick(at(6, 30), senders=w.senders)
    assert locked == TickCounts(tenants=1, schedules=1, locked=1)
    assert w.broker.targets == [] and await _commands() == []
    assert await _last_boundary(w.schedule) == at(6, 0)  # claimed all the same

    await _set_lock(w.site, False)
    unlocked = await run_tick(at(6, 31), senders=w.senders)
    assert unlocked == TickCounts(tenants=1, schedules=1)
    assert w.broker.targets == []

    noon = await run_tick(at(12, 0), senders=w.senders)
    assert noon.fired == 1
    assert w.sent() == [(i, "start_defrost", {}) for i in _ids_sorted(w.devices)]


async def test_manual_command_stands_until_next_boundary() -> None:
    w = await _world(devices=1)
    user = await make_user("operator@acme.example", tenant=w.tenant, role="operator")
    await run_tick(at(6, 30), senders=w.senders)
    manual = await issue_command(
        w.tenant.id,
        w.devices[0].id,
        "set_setpoint",
        {"value": 2},
        issuer=UserIssuer(user.id),
        senders=w.senders,
        now=at(7, 0),
    )
    assert manual.status == "dispatched"
    later = await run_tick(at(11, 0), senders=w.senders)
    assert later.fired == 0 and later.commands == 0
    assert w.sent()[-1] == ("fridge-0", "set_setpoint", {"value": 2})  # still in force
    await run_tick(at(12, 0), senders=w.senders)
    assert w.sent()[-1] == ("fridge-0", "start_defrost", {})


async def test_only_profile_type_in_service_live_devices_commanded() -> None:
    w = await _world(devices=2)
    other_type = await _typed(w.tenant, "Door controller")
    await make_device(w.zone, other_type, "door-1", "Door 1")
    out_of_service = await make_device(w.zone, w.device_type, "fridge-oos", "Fridge oos")
    deleted = await make_device(w.zone, w.device_type, "fridge-gone", "Fridge gone")
    other_zone = await make_zone(w.site, "Freezer 2")
    await make_device(other_zone, w.device_type, "fridge-elsewhere", "Fridge elsewhere")
    async with system_session() as s:
        await s.execute(
            update(Device).where(Device.id == out_of_service.id).values(in_service=False)
        )
        await s.execute(update(Device).where(Device.id == deleted.id).values(deleted_at=at(0)))

    counts = await run_tick(at(6, 30), senders=w.senders)
    assert counts.commands == 2 and counts.dispatched == 2
    assert [t.external_id for t in w.broker.targets] == _ids_sorted(w.devices)  # in id order


async def test_disabled_schedule_and_deleted_zone_skipped() -> None:
    w = await _world(devices=1)
    async with system_session() as s:
        await s.execute(
            update(ZoneSchedule).where(ZoneSchedule.id == w.schedule.id).values(enabled=False)
        )
    gone_zone = await make_zone(w.site, "Freezer 2")
    await make_device(gone_zone, w.device_type, "fridge-gone", "Fridge gone")
    gone = await _schedule(gone_zone, w.device_type, STEPS)
    async with system_session() as s:
        await s.execute(update(Zone).where(Zone.id == gone_zone.id).values(deleted_at=at(0)))

    counts = await run_tick(at(6, 30), senders=w.senders)
    assert counts == TickCounts(tenants=1)
    assert w.broker.targets == []
    assert await _last_boundary(w.schedule) is None
    assert await _last_boundary(gone) is None


async def _fire_after_edit(w: World, edit: Any) -> TickCounts:
    """Snapshot the schedules, apply ``edit`` (an admin's change), then fire from the snapshot."""
    (due,) = await _schedules(w.tenant.id)
    async with system_session() as s:
        await edit(s)
    counts = TickCounts()
    await _apply(w.tenant.id, due, at(6, 30), w.senders, counts)
    return counts


@pytest.mark.parametrize("edit", ["disable", "delete", "repoint", "drop_profile"])
async def test_edit_between_snapshot_and_claim_is_not_fired(edit: str) -> None:
    """The claim is the gate: a schedule disabled, deleted or re-pointed since the list is idle."""
    w = await _world(devices=1)

    async def apply(s: Any) -> None:
        mine = ZoneSchedule.id == w.schedule.id
        if edit == "disable":
            await s.execute(update(ZoneSchedule).where(mine).values(enabled=False))
        elif edit == "delete":
            await s.execute(update(ZoneSchedule).where(mine).values(deleted_at=at(0)))
        elif edit == "repoint":
            other = ControlProfile(
                tenant_id=w.tenant.id,
                name="Other",
                device_type_id=w.device_type.id,
                steps=[{"at": "06:00", "command": "start_defrost", "params": {}}],
            )
            s.add(other)
            await s.flush()
            await s.execute(
                update(ZoneSchedule).where(mine).values(profile_id=other.id, last_boundary_at=None)
            )
        else:
            await s.execute(
                update(ControlProfile)
                .where(ControlProfile.id == w.schedule.profile_id)
                .values(deleted_at=at(0))
            )

    counts = await _fire_after_edit(w, apply)
    assert counts == TickCounts()
    assert w.broker.targets == []
    assert await _commands() == []
    assert await _last_boundary(w.schedule) is None


async def test_step_edit_between_snapshot_and_claim_is_honoured() -> None:
    w = await _world(devices=1)

    async def edit(s: Any) -> None:
        await s.execute(
            update(ControlProfile)
            .where(ControlProfile.device_type_id == w.device_type.id)
            .values(steps=[{"at": "06:00", "command": "set_setpoint", "params": {"value": -5}}])
        )

    counts = await _fire_after_edit(w, edit)
    assert counts.fired == 1
    assert w.sent() == [("fridge-0", "set_setpoint", {"value": -5})]


async def test_commands_get_their_own_created_at() -> None:
    w = await _world(devices=1)
    await run_tick(at(6, 30), senders=w.senders)  # the injected now is the boundary clock only
    (row,) = await _commands()
    assert row.created_at != at(6, 30)
    assert abs(datetime.now(UTC) - row.created_at) < timedelta(minutes=5)


async def test_stale_pending_rejected_abandoned() -> None:
    w = await _world(devices=1)
    now = at(9, 0)  # nothing to fire: the 06:00 boundary is already claimed
    async with system_session() as s:
        await s.execute(
            update(ZoneSchedule)
            .where(ZoneSchedule.id == w.schedule.id)
            .values(last_boundary_at=at(6, 0))
        )

    async def insert(status: str, age: timedelta) -> uuid.UUID:
        async with system_session() as s:
            row = Command(
                tenant_id=w.tenant.id,
                device_id=w.devices[0].id,
                site_id=w.site.id,
                name="start_defrost",
                params={},
                transport="broker",
                status=status,
                schedule_id=w.schedule.id,
                created_at=now - age,
            )
            s.add(row)
            await s.flush()
            return row.id

    stale = await insert("pending", timedelta(minutes=5, seconds=1))
    fresh = await insert("pending", timedelta(minutes=4))
    done = await insert("dispatched", timedelta(hours=1))

    counts = await run_tick(now, senders=w.senders)
    assert counts == TickCounts(tenants=1, schedules=1, abandoned=1)
    rows = {r.id: r for r in await _commands()}
    assert rows[stale].status == "rejected"
    assert rows[stale].retryable is True
    assert rows[stale].error == {"class": "abandoned", "message": commands.MESSAGES["abandoned"]}
    assert rows[stale].finished_at == now
    assert rows[fresh].status == "pending" and rows[fresh].finished_at is None
    assert rows[done].status == "dispatched" and rows[done].error is None


async def test_type_commands_changed_after_profile_counts_rejected() -> None:
    w = await _world()
    async with system_session() as s:  # start_defrost is no longer declared
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS[:1]), "id": w.device_type.id},
        )
    counts = await run_tick(at(12, 30), senders=w.senders)
    assert counts == TickCounts(
        tenants=1, schedules=1, fired=1, commands=2, dispatched=0, rejected=2
    )
    assert w.broker.targets == [] and await _commands() == []
    # The tick carries on: the next boundary still fires.
    night = await run_tick(at(22, 0), senders=w.senders)
    assert night.dispatched == 2


async def test_tick_route_requires_scheduler_secret(
    app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(devices=1)
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    inner.state.senders = w.senders
    url = "/internal/control/tick"
    assert (await client.post(url)).status_code == 401
    assert (await client.post(url, headers={"Authorization": "Bearer nope"})).status_code == 401
    assert w.broker.targets == []

    r = await client.post(url, headers={"Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"})
    assert r.status_code == 200, r.text
    assert set(r.json()) == {
        "tenants",
        "schedules",
        "fired",
        "locked",
        "commands",
        "dispatched",
        "rejected",
        "abandoned",
        "skipped",
    }
    assert r.json()["tenants"] == 1 and r.json()["schedules"] == 1
    # Whatever the wall clock, the first tick fires the latest boundary: one command.
    assert r.json()["fired"] == 1 and r.json()["dispatched"] == 1
    assert len(w.broker.targets) == 1


class SlowBroker(FakeBroker):
    """Each send moves the injected clock on by ``seconds``."""

    def __init__(self, elapsed: list[float], seconds: float) -> None:
        super().__init__()
        self.elapsed = elapsed
        self.seconds = seconds

    async def send(self, target: SendTarget) -> str | None:
        self.elapsed[0] += self.seconds
        return await super().send(target)


async def test_tick_budget_stops_new_work_and_counts_skipped() -> None:
    """A schedule not started within the budget is left unclaimed, counted ``skipped``, and
    fires on the next tick. A schedule already started finishes its sends."""
    w = await _world(devices=2)
    other_zone = await make_zone(w.site, "Freezer 2")
    await make_device(other_zone, w.device_type, "fridge-other", "Fridge other")
    other = await _schedule(other_zone, w.device_type, STEPS)
    first, second = rotated(sorted([w.schedule, other], key=lambda s: s.id), at(6, 30))
    elapsed = [0.0]
    senders = Senders(broker=SlowBroker(elapsed, 200), vendor=FakeBroker())
    counts = await run_tick(at(6, 30), senders=senders, clock=lambda: elapsed[0])
    sends_of_first = 2 if first is w.schedule else 1
    # The first schedule started at 0 s and sent every command, even past the budget; the
    # second would start at 200 s or later, past the 120 s budget.
    assert counts == TickCounts(
        tenants=1,
        schedules=2,
        fired=1,
        commands=sends_of_first,
        dispatched=sends_of_first,
        skipped=1,
    )
    assert await _last_boundary(first) == at(6, 0)
    assert await _last_boundary(second) is None

    later = await run_tick(at(6, 31), senders=senders, clock=lambda: 0.0)
    assert (later.fired, later.skipped) == (1, 0)
    assert await _last_boundary(second) == at(6, 0)


async def test_tick_budget_breach_between_tenants_counts_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The budget runs out after the first tenant's schedule: the other tenant's schedule is
    still listed, counted ``skipped`` and left unclaimed, and one warning gives the count."""
    w = await _world(devices=1)
    late = await make_tenant("zeta")
    late_site = await make_site(late, timezone="UTC")
    await _set_lock(late_site, False)
    late_type = await _typed(late)
    late_zone = await make_zone(late_site)
    await make_device(late_zone, late_type, "fridge-z", "Fridge Z")
    late_schedule = await _schedule(late_zone, late_type, STEPS)
    by_tenant = sorted([(w.tenant.id, w.schedule), (late.id, late_schedule)], key=lambda p: p[0])
    (_, reached), (_, unreached) = rotated(by_tenant, at(6, 30))

    elapsed = [0.0]
    senders = Senders(broker=SlowBroker(elapsed, 500), vendor=FakeBroker())
    with caplog.at_level(logging.WARNING, logger="sentrel.control.tick"):
        counts = await run_tick(at(6, 30), senders=senders, clock=lambda: elapsed[0])
    assert counts == TickCounts(
        tenants=2, schedules=2, fired=1, commands=1, dispatched=1, skipped=1
    )
    assert await _last_boundary(reached) == at(6, 0)
    assert await _last_boundary(unreached) is None
    [warning] = [r for r in caplog.records if r.name == "sentrel.control.tick"]
    assert warning.levelno == logging.WARNING
    assert "1 schedules skipped" in warning.getMessage()
    for named in (w.tenant.id, late.id, w.schedule.id, late_schedule.id):
        assert str(named) not in warning.getMessage()


async def test_tick_rotates_its_start_so_a_cut_list_is_not_always_the_same() -> None:
    """With a budget that fits one schedule, two runs a minute apart start different ones."""
    w = await _world(devices=1)
    other_zone = await make_zone(w.site, "Freezer 2")
    await make_device(other_zone, w.device_type, "fridge-other", "Fridge other")
    other = await _schedule(other_zone, w.device_type, STEPS)
    started = []
    elapsed = [0.0]
    for minute in (30, 31):
        async with system_session() as s:
            await s.execute(update(ZoneSchedule).values(last_boundary_at=None))
        elapsed[0] = 0.0
        senders = Senders(broker=SlowBroker(elapsed, 200), vendor=FakeBroker())
        counts = await run_tick(at(6, minute), senders=senders, clock=lambda: elapsed[0])
        assert (counts.fired, counts.skipped) == (1, 1)
        claimed = [s for s in (w.schedule, other) if await _last_boundary(s) is not None]
        started.append(claimed[0].id)
    assert started[0] != started[1]


def test_tick_budget_is_under_the_scheduler_timeout() -> None:
    from sentrel import scheduler
    from sentrel.control import tick
    from sentrel.vendors import events

    assert scheduler.DEFAULT_TICK_INTERVAL_S == scheduler.TICK_CADENCE_MINUTES * 60 == 60
    assert tick.TICK_BUDGET_S == 120
    assert events.EVENT_PULL_BUDGET_S == 120
    assert tick.TICK_BUDGET_S < scheduler.TICK_TIMEOUT_S
    assert events.EVENT_PULL_BUDGET_S < scheduler.EVENTS_TIMEOUT_S
