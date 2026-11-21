"""The silence sweep: device silence, gateway silence with suppression, shelf expiry, and the
internal route the scheduler calls. The clock is driven by passing ``now``; nothing sleeps."""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from sentrel.alarms import silence
from sentrel.alarms.models import Alarm
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Zone
from sentrel.telemetry.models import LatestRow
from sentrel.telemetry.receptions import Reception, record_reception
from sentrel.tenancy.models import Tenant
from tests.conftest import TEST_SCHEDULER_SECRET
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_zone,
)

URL = "/internal/alarms/sweep"
INTERVAL = 60  # seconds; threshold 180 unless stale_after is set
NOW = datetime.now(UTC).replace(microsecond=0)


@dataclass
class World:
    tenant: Tenant
    zone: Zone
    device_type: DeviceType


async def _world(
    slug: str = "acme", interval: int | None = INTERVAL, stale_after: int | None = None
) -> World:
    tenant = await make_tenant(slug)
    zone = await make_zone(await make_site(tenant))
    device_type = await make_device_type(tenant)
    async with system_session() as s:
        await s.execute(
            update(DeviceType)
            .where(DeviceType.id == device_type.id)
            .values(reporting_interval_seconds=interval, stale_after_seconds=stale_after)
        )
    return World(tenant, zone, device_type)


async def _device(w: World, n: int = 1, gateway: Gateway | None = None) -> Device:
    return await make_device(w.zone, w.device_type, f"dev-{n}", f"Device {n}", gateway=gateway)


async def _gateway(w: World, n: int = 1, kind: str = "physical") -> Gateway:
    async with system_session() as s:
        site_id = (await s.execute(select(Zone.site_id).where(Zone.id == w.zone.id))).scalar_one()
    gateway = Gateway(
        tenant_id=w.tenant.id, site_id=site_id, kind=kind, transport="broker", name=f"GW {n}"
    )
    async with system_session() as s:
        s.add(gateway)
    return gateway


async def _seen(device: Device, at: datetime) -> None:
    """A latest value for the device at ``at`` (the newest wins, as ingest would leave it)."""
    async with system_session() as s:
        stmt = insert(LatestRow).values(
            tenant_id=device.tenant_id,
            device_id=device.id,
            channel_key="air.temperature",
            ts=at,
            val_num=4.0,
        )
        await s.execute(
            stmt.on_conflict_do_update(
                index_elements=[LatestRow.device_id, LatestRow.channel_key],
                set_={"ts": stmt.excluded.ts},
            )
        )


async def _heard(gateway: Gateway, at: datetime) -> None:
    async with tenant_session(gateway.tenant_id) as db:
        await record_reception(
            db,
            tenant_id=gateway.tenant_id,
            reception=Reception(
                gateway_id=gateway.id,
                received_at=at,
                message_id=f"m-{uuid.uuid4()}",
                device_id=None,
                external_id="dev-1",
                payload_sha256=hashlib.sha256(b"x").digest(),
                payload_size=1,
                outcome="stored",
            ),
        )


async def _alarms(**where: Any) -> list[Alarm]:
    async with system_session() as s:
        stmt = select(Alarm).order_by(Alarm.raised_at, Alarm.id)
        for column, value in where.items():
            stmt = stmt.where(getattr(Alarm, column) == value)
        return list((await s.scalars(stmt)).all())


async def _open(**where: Any) -> list[Alarm]:
    return [a for a in await _alarms(**where) if a.status != "cleared"]


def _ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


# ---- device silence -------------------------------------------------------------------


async def test_stale_device_raises_silence() -> None:
    w = await _world()
    device = await _device(w)
    await _seen(device, _ago(181))

    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.raised == 1
    [alarm] = await _open(device_id=device.id)
    assert (alarm.kind, alarm.rule_key, alarm.severity, alarm.status) == (
        "silence",
        "silence",
        "major",
        "active",
    )
    assert alarm.last_value == {"lastSeen": _ago(181).isoformat(), "thresholdSeconds": 180}

    later = NOW + timedelta(seconds=60)
    counts = await silence.sweep_tenant(w.tenant.id, later)
    assert (counts.raised, counts.touched) == (0, 1)
    [alarm] = await _open(device_id=device.id)
    assert alarm.last_evaluated_at == later


async def test_fresh_reading_clears_silence() -> None:
    w = await _world()
    device = await _device(w)
    await _seen(device, _ago(500))
    await silence.sweep_tenant(w.tenant.id, NOW)
    assert len(await _open(device_id=device.id)) == 1

    await _seen(device, _ago(10))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.cleared, counts.ok) == (1, 1)
    [alarm] = await _alarms(device_id=device.id)
    assert (alarm.status, alarm.clear_reason) == ("cleared", "recovered")

    # Within the threshold exactly: not stale.
    counts = await silence.sweep_tenant(w.tenant.id, _ago(10) + timedelta(seconds=180))
    assert (counts.raised, counts.ok) == (0, 1)


async def test_device_without_threshold_never_alarmed() -> None:
    w = await _world(interval=None)
    device = await _device(w)
    await _seen(device, _ago(86400 * 3))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.raised == 0
    assert await _alarms() == []


async def test_never_reported_device_skipped() -> None:
    w = await _world()
    await _device(w)
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.raised, counts.skipped) == (0, 1)
    assert await _alarms() == []


def test_threshold_three_intervals_or_explicit() -> None:
    assert silence.silence_threshold(60, None) == 180
    assert silence.silence_threshold(60, 100) == 100
    assert silence.silence_threshold(None, 100) == 100
    assert silence.silence_threshold(None, None) is None

    assert silence.is_stale(None, 180, NOW) is None
    assert silence.is_stale(_ago(500), None, NOW) is None
    assert silence.is_stale(_ago(180), 180, NOW) is False
    assert silence.is_stale(_ago(181), 180, NOW) is True


async def test_explicit_stale_after_used_by_sweep() -> None:
    w = await _world(interval=60, stale_after=600)
    device = await _device(w)
    await _seen(device, _ago(300))  # stale at 3 intervals, fresh at 600 s
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.raised, counts.ok) == (0, 1)


async def test_not_in_service_device_skipped() -> None:
    w = await _world()
    device = await _device(w)
    await _seen(device, _ago(500))
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == device.id).values(in_service=False))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.raised, counts.skipped) == (0, 1)
    assert await _alarms() == []


async def test_deleted_device_not_swept() -> None:
    w = await _world()
    device = await _device(w)
    await _seen(device, _ago(500))
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == device.id).values(deleted_at=NOW))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.raised == 0
    assert await _alarms() == []


# ---- gateway silence ------------------------------------------------------------------


async def test_silent_gateway_raises_one_alarm_and_suppresses_devices() -> None:
    w = await _world()
    gateway = await _gateway(w)
    devices = [await _device(w, n, gateway) for n in (1, 2, 3)]
    for device in devices:
        await _seen(device, _ago(900))
    await _heard(gateway, _ago(900))

    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.gateways_silent, counts.suppressed, counts.raised) == (1, 3, 1)
    [alarm] = await _open()
    assert alarm.gateway_id == gateway.id
    assert (alarm.kind, alarm.rule_key, alarm.severity) == (
        "gateway_silence",
        "gateway_silence",
        "major",
    )
    assert alarm.last_value == {"lastHeard": _ago(900).isoformat(), "thresholdSeconds": 180}


async def test_gateway_threshold_is_smallest_among_its_devices() -> None:
    w = await _world(interval=600)  # threshold 1800
    gateway = await _gateway(w)
    other_type = await make_device_type(w.tenant, "Fast sensor")
    async with system_session() as s:
        await s.execute(
            update(DeviceType)
            .where(DeviceType.id == other_type.id)
            .values(reporting_interval_seconds=100)  # threshold 300
        )
    await _device(w, 1, gateway)
    out = await make_device(w.zone, other_type, "dev-2", "Device 2", gateway=gateway)
    async with system_session() as s:  # out of service: its threshold does not count
        await s.execute(update(Device).where(Device.id == out.id).values(in_service=False))
    await make_device(w.zone, other_type, "dev-3", "Device 3", gateway=gateway)
    await _heard(gateway, _ago(301))

    await silence.sweep_tenant(w.tenant.id, NOW)
    [alarm] = await _open(gateway_id=gateway.id)
    assert alarm.last_value["thresholdSeconds"] == 300


async def test_gateway_recovery_clears_and_devices_evaluated_next_sweep() -> None:
    w = await _world()
    gateway = await _gateway(w)
    devices = [await _device(w, n, gateway) for n in (1, 2)]
    for device in devices:
        await _seen(device, _ago(900))
    await _heard(gateway, _ago(900))
    await silence.sweep_tenant(w.tenant.id, NOW)
    assert len(await _open(gateway_id=gateway.id)) == 1

    # The gateway is heard again, the first device reports, the second stays quiet.
    await _heard(gateway, _ago(5))
    await _seen(devices[0], _ago(5))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.gateways_silent == 0
    assert counts.suppressed == 0
    [gw_alarm] = await _alarms(gateway_id=gateway.id)
    assert (gw_alarm.status, gw_alarm.clear_reason) == ("cleared", "recovered")
    assert await _open(device_id=devices[0].id) == []
    [quiet] = await _open(device_id=devices[1].id)
    assert quiet.kind == "silence"


async def test_gateway_never_heard_not_evaluated() -> None:
    w = await _world()
    gateway = await _gateway(w)
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(900))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.gateways_silent == 0
    assert await _open(gateway_id=gateway.id) == []
    # Not silent, so the device is evaluated on its own.
    [alarm] = await _open(device_id=device.id)
    assert alarm.kind == "silence"


async def test_self_reporting_gateway_not_evaluated() -> None:
    w = await _world()
    gateway = await _gateway(w, kind="self_reporting")
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(900))
    await _heard(gateway, _ago(900))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.gateways_silent, counts.suppressed) == (0, 0)
    assert await _open(gateway_id=gateway.id) == []
    [alarm] = await _open(device_id=device.id)
    assert alarm.kind == "silence"


async def test_open_device_silence_frozen_while_gateway_silent() -> None:
    w = await _world()
    gateway = await _gateway(w)
    device = await _device(w, 1, gateway)
    await _heard(gateway, _ago(10))
    await _seen(device, _ago(500))
    await silence.sweep_tenant(w.tenant.id, NOW)  # gateway fine, device silent
    [before] = await _open(device_id=device.id)

    # The gateway goes silent; the device even reports fresh data in its log.
    later = NOW + timedelta(seconds=600)
    await _seen(device, later - timedelta(seconds=5))
    counts = await silence.sweep_tenant(w.tenant.id, later)
    assert (counts.gateways_silent, counts.suppressed) == (1, 1)
    [after] = await _open(device_id=device.id)
    assert after.id == before.id
    assert after.last_evaluated_at == before.last_evaluated_at
    assert after.last_value == before.last_value


async def test_deleted_gateway_not_evaluated() -> None:
    w = await _world()
    gateway = await _gateway(w)
    await _device(w, 1, gateway)
    await _heard(gateway, _ago(900))
    async with system_session() as s:
        await s.execute(update(Gateway).where(Gateway.id == gateway.id).values(deleted_at=NOW))
    await silence.sweep_tenant(w.tenant.id, NOW)
    assert await _open(gateway_id=gateway.id) == []


# ---- shelf expiry ---------------------------------------------------------------------


async def test_shelf_expiry_returns_to_prior_status() -> None:
    w = await _world()
    acked, plain, pending = [await _device(w, n) for n in (1, 2, 3)]
    for device in (acked, plain, pending):
        await _seen(device, _ago(500))
    await silence.sweep_tenant(w.tenant.id, NOW)
    user = uuid.uuid4()
    async with system_session() as s:
        shelf = {"status": "shelved", "shelved_at": _ago(60), "shelved_by": user}
        await s.execute(
            update(Alarm)
            .where(Alarm.device_id == acked.id)
            .values(**shelf, shelved_until=NOW, acknowledged_at=_ago(70), acknowledged_by=user)
        )
        await s.execute(
            update(Alarm).where(Alarm.device_id == plain.id).values(**shelf, shelved_until=_ago(1))
        )
        await s.execute(
            update(Alarm)
            .where(Alarm.device_id == pending.id)
            .values(**shelf, shelved_until=NOW + timedelta(seconds=1))
        )

    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.unshelved == 2
    [a] = await _open(device_id=acked.id)
    assert (a.status, a.acknowledged_at, a.acknowledged_by) == ("acknowledged", _ago(70), user)
    assert (a.shelved_until, a.shelved_at, a.shelved_by) == (None, None, None)
    [p] = await _open(device_id=plain.id)
    assert (p.status, p.shelved_until) == ("active", None)
    [still] = await _open(device_id=pending.id)
    assert still.status == "shelved"


# ---- robustness, route, scheduler -----------------------------------------------------


async def test_one_failing_target_does_not_stop_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    devices = [await _device(w, n) for n in (1, 2, 3)]
    for device in devices:
        await _seen(device, _ago(500))
    bad = devices[1].id
    real = silence.sweep_device

    async def flaky(tenant_id: uuid.UUID, device_id: uuid.UUID, **kw: Any) -> Any:
        if device_id == bad:
            raise RuntimeError("boom")
        return await real(tenant_id, device_id, **kw)

    monkeypatch.setattr(silence, "sweep_device", flaky)
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.errored, counts.raised) == (1, 2)
    assert await _open(device_id=bad) == []
    assert len(await _open()) == 2


async def test_sweep_requires_scheduler_secret(client: httpx.AsyncClient) -> None:
    assert (await client.post(URL)).status_code == 401
    wrong = await client.post(URL, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthenticated"

    w = await _world()
    other = await _world("other")
    gone = await _world("gone")
    for world in (w, other, gone):
        await _seen(await _device(world), datetime.now(UTC) - timedelta(seconds=900))
    async with system_session() as s:
        await s.execute(update(Tenant).where(Tenant.id == gone.tenant.id).values(deleted_at=NOW))

    response = await client.post(URL, headers={"Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "tenants": 2,
        "gatewaysSilent": 0,
        "feedsDown": 0,
        "raised": 2,
        "touched": 0,
        "cleared": 0,
        "suppressed": 0,
        "ok": 0,
        "skipped": 0,
        "unshelved": 0,
        "errored": 0,
    }
    assert {a.tenant_id for a in await _open()} == {w.tenant.id, other.tenant.id}


# ---- targets that stop being evaluable ------------------------------------------------


async def test_type_losing_threshold_clears_silence_alarms() -> None:
    w = await _world()
    open_one, shelved = await _device(w, 1), await _device(w, 2)
    for device in (open_one, shelved):
        await _seen(device, _ago(500))
    await silence.sweep_tenant(w.tenant.id, NOW)
    async with system_session() as s:
        await s.execute(
            update(Alarm)
            .where(Alarm.device_id == shelved.id)
            .values(status="shelved", shelved_at=NOW, shelved_until=NOW + timedelta(hours=1))
        )
        await s.execute(
            update(DeviceType)
            .where(DeviceType.id == w.device_type.id)
            .values(reporting_interval_seconds=None, stale_after_seconds=None)
        )

    counts = await silence.sweep_tenant(w.tenant.id, NOW + timedelta(seconds=60))
    assert (counts.cleared, counts.raised, counts.touched) == (2, 0, 0)
    for device in (open_one, shelved):
        [alarm] = await _alarms(device_id=device.id)
        assert (alarm.status, alarm.clear_reason) == ("cleared", "rule_removed")
    # Nothing left to look at on the next sweep.
    counts = await silence.sweep_tenant(w.tenant.id, NOW + timedelta(seconds=120))
    assert (counts.cleared, counts.skipped) == (0, 0)


async def test_gateway_losing_last_thresholded_device_clears_gateway_silence() -> None:
    w = await _world()
    gateway = await _gateway(w)
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(900))
    await _heard(gateway, _ago(900))
    await silence.sweep_tenant(w.tenant.id, NOW)
    assert len(await _open(gateway_id=gateway.id)) == 1

    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == device.id).values(in_service=False))
    counts = await silence.sweep_tenant(w.tenant.id, NOW + timedelta(seconds=60))
    assert counts.cleared == 1
    [alarm] = await _alarms(gateway_id=gateway.id)
    assert (alarm.status, alarm.clear_reason) == ("cleared", "rule_removed")
