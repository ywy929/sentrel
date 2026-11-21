"""Vendor feed health in the silence sweep: ``feed_failure`` alarms on ``vendor_cloud`` gateways,
and suppression of their devices' silence alarms while the feed is down."""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from sentrel.alarms import silence
from sentrel.alarms.models import Alarm
from sentrel.db.session import system_session
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Zone
from sentrel.vendors.models import VendorIntegration
from tests.conftest import auth_headers
from tests.factories import make_integration, make_user
from tests.test_alarm_sweep import (
    NOW,
    World,
    _ago,
    _alarms,
    _device,
    _gateway,
    _heard,
    _open,
    _seen,
    _world,
)

PULL_INTERVAL = 300  # feed down after 900 s without a pull attempt
VENDOR_SILENT = 1201  # seconds; past a vendor device's threshold, 4 pull intervals


async def _vendor_gateway(w: World, n: int = 1) -> tuple[Gateway, VendorIntegration]:
    integration = await make_integration(
        w.tenant, name=f"Cloud {n}", pull_interval_seconds=PULL_INTERVAL
    )
    async with system_session() as s:
        site_id = (await s.execute(select(Zone.site_id).where(Zone.id == w.zone.id))).scalar_one()
        gateway = Gateway(
            tenant_id=w.tenant.id,
            site_id=site_id,
            kind="vendor_cloud",
            transport="vendor_api",
            name=f"Vendor GW {n}",
            integration_id=integration.id,
            last_pull_attempt_at=_ago(60),
        )
        s.add(gateway)
    return gateway, integration


async def _markers(gateway: Gateway, **values: Any) -> None:
    async with system_session() as s:
        await s.execute(update(Gateway).where(Gateway.id == gateway.id).values(**values))


async def _set_integration(integration: VendorIntegration, **values: Any) -> None:
    async with system_session() as s:
        await s.execute(
            update(VendorIntegration).where(VendorIntegration.id == integration.id).values(**values)
        )


async def _feed_alarm(gateway: Gateway) -> Alarm:
    [alarm] = await _open(gateway_id=gateway.id)
    assert (alarm.kind, alarm.rule_key, alarm.severity) == ("feed_failure", "feed_failure", "major")
    return alarm


# ---- feed down ------------------------------------------------------------------------


async def test_pull_failures_raise_feed_failure_and_suppress_devices() -> None:
    w = await _world()
    gateway, _ = await _vendor_gateway(w)
    quiet, frozen = await _device(w, 1, gateway), await _device(w, 2, gateway)
    await _seen(quiet, _ago(VENDOR_SILENT))
    await _seen(frozen, _ago(VENDOR_SILENT))
    await _markers(gateway, consecutive_pull_failures=2)  # two failures: still up
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.raised, counts.suppressed) == (0, 2, 0)
    assert await _open(gateway_id=gateway.id) == []
    [before] = await _open(device_id=frozen.id)
    async with system_session() as s:  # the quiet device's alarm is cleared by hand
        await s.execute(
            update(Alarm)
            .where(Alarm.device_id == quiet.id)
            .values(status="cleared", cleared_at=NOW, clear_reason="manual")
        )

    await _markers(gateway, consecutive_pull_failures=3)
    later = NOW + timedelta(seconds=60)
    await _seen(frozen, later - timedelta(seconds=5))  # fresh, but the feed is down
    counts = await silence.sweep_tenant(w.tenant.id, later)
    assert (counts.feeds_down, counts.raised, counts.suppressed) == (1, 1, 2)
    assert counts.cleared == 0
    alarm = await _feed_alarm(gateway)
    assert alarm.last_value == {
        "reason": "pull_failures",
        "consecutiveFailures": 3,
        "lastAttemptAt": _ago(60).isoformat(),
    }
    # Suppressed: the quiet device is not raised, the frozen one neither cleared nor touched.
    assert await _open(device_id=quiet.id) == []
    [after] = await _open(device_id=frozen.id)
    assert (after.id, after.last_evaluated_at, after.last_value) == (
        before.id,
        before.last_evaluated_at,
        before.last_value,
    )

    # Still down on the next sweep: the one alarm is touched.
    counts = await silence.sweep_tenant(w.tenant.id, later + timedelta(seconds=60))
    assert (counts.feeds_down, counts.raised, counts.touched) == (1, 0, 1)
    assert (await _feed_alarm(gateway)).id == alarm.id


async def test_auth_failed_integration_is_feed_down() -> None:
    w = await _world()
    gateway, integration = await _vendor_gateway(w)
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(900))
    await _set_integration(integration, status="auth_failed")
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.suppressed) == (1, 1)
    alarm = await _feed_alarm(gateway)
    assert alarm.last_value == {
        "reason": "auth_failed",
        "consecutiveFailures": 0,
        "lastAttemptAt": _ago(60).isoformat(),
    }
    assert await _open(device_id=device.id) == []


async def test_disabled_integration_is_feed_down() -> None:
    w = await _world()
    disabled_gw, disabled = await _vendor_gateway(w, 1)
    deleted_gw, deleted = await _vendor_gateway(w, 2)
    for n, gateway in ((1, disabled_gw), (2, deleted_gw)):
        await _seen(await _device(w, n, gateway), _ago(900))
    # Disabled outranks the other reasons.
    await _set_integration(disabled, enabled=False, status="auth_failed")
    await _set_integration(deleted, deleted_at=NOW)
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.raised, counts.suppressed) == (2, 2, 2)
    assert (await _feed_alarm(disabled_gw)).last_value["reason"] == "integration_disabled"
    assert (await _feed_alarm(deleted_gw)).last_value["reason"] == "integration_deleted"


async def test_no_recent_pull_is_feed_down() -> None:
    w = await _world()
    gateway, _ = await _vendor_gateway(w)
    await _device(w, 1, gateway)
    await _markers(gateway, last_pull_attempt_at=_ago(900))  # exactly 3 intervals: up
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.ok) == (0, 1)
    assert await _open(gateway_id=gateway.id) == []

    await _markers(gateway, last_pull_attempt_at=_ago(901))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.feeds_down == 1
    assert (await _feed_alarm(gateway)).last_value == {
        "reason": "no_recent_pull",
        "consecutiveFailures": 0,
        "lastAttemptAt": _ago(901).isoformat(),
    }


async def test_never_attempted_gateway_measures_from_created_at() -> None:
    w = await _world()
    gateway, _ = await _vendor_gateway(w)
    await _device(w, 1, gateway)
    # Just created and never pulled: not down before its first scheduled pull.
    await _markers(gateway, last_pull_attempt_at=None, created_at=_ago(900))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.feeds_down == 0
    assert await _open(gateway_id=gateway.id) == []

    await _markers(gateway, created_at=_ago(901))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert counts.feeds_down == 1
    assert (await _feed_alarm(gateway)).last_value == {
        "reason": "no_recent_pull",
        "consecutiveFailures": 0,
        "lastAttemptAt": None,
    }


# ---- recovery and targets that stop being evaluable ----------------------------------


async def test_feed_recovery_clears_and_devices_evaluated() -> None:
    w = await _world()
    gateway, _ = await _vendor_gateway(w)
    fresh, quiet = await _device(w, 1, gateway), await _device(w, 2, gateway)
    for device in (fresh, quiet):
        await _seen(device, _ago(VENDOR_SILENT))
    await _markers(gateway, consecutive_pull_failures=5)
    await silence.sweep_tenant(w.tenant.id, NOW)
    await _feed_alarm(gateway)

    # A pull succeeds: the markers clear; one device has reported, the other stays quiet.
    await _markers(gateway, consecutive_pull_failures=0, last_pull_attempt_at=_ago(5))
    await _seen(fresh, _ago(5))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.suppressed) == (0, 0)
    [feed] = await _alarms(gateway_id=gateway.id)
    assert (feed.status, feed.clear_reason) == ("cleared", "recovered")
    assert await _open(device_id=fresh.id) == []
    [alarm] = await _open(device_id=quiet.id)
    assert alarm.kind == "silence"


async def test_feed_failure_cleared_when_gateway_has_no_devices() -> None:
    w = await _world()
    empty, _ = await _vendor_gateway(w, 1)
    await _markers(empty, consecutive_pull_failures=3)
    counts = await silence.sweep_tenant(w.tenant.id, NOW)  # nothing behind it: not evaluated
    assert (counts.feeds_down, counts.raised) == (0, 0)
    assert await _open(gateway_id=empty.id) == []

    gateway, _ = await _vendor_gateway(w, 2)
    device = await _device(w, 1, gateway)
    await _markers(gateway, consecutive_pull_failures=3)
    await silence.sweep_tenant(w.tenant.id, NOW)
    await _feed_alarm(gateway)
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == device.id).values(deleted_at=NOW))
    counts = await silence.sweep_tenant(w.tenant.id, NOW + timedelta(seconds=60))
    assert (counts.feeds_down, counts.cleared) == (0, 1)
    [feed] = await _alarms(gateway_id=gateway.id)
    assert (feed.status, feed.clear_reason) == ("cleared", "rule_removed")


async def test_feed_failure_cleared_when_no_device_is_in_service() -> None:
    w = await _world()
    gateway, _ = await _vendor_gateway(w)
    device = await _device(w, 1, gateway)
    await _markers(gateway, consecutive_pull_failures=3)
    await silence.sweep_tenant(w.tenant.id, NOW)
    await _feed_alarm(gateway)
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == device.id).values(in_service=False))
    counts = await silence.sweep_tenant(w.tenant.id, NOW + timedelta(seconds=60))
    assert (counts.feeds_down, counts.cleared) == (0, 1)
    [feed] = await _alarms(gateway_id=gateway.id)
    assert (feed.status, feed.clear_reason) == ("cleared", "rule_removed")


async def test_failed_feed_evaluation_keeps_devices_suppressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world()
    gateway, _ = await _vendor_gateway(w)
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(900))
    await _markers(gateway, consecutive_pull_failures=3)
    await silence.sweep_tenant(w.tenant.id, NOW)
    await _feed_alarm(gateway)

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(silence, "sweep_feed", broken)
    counts = await silence.sweep_tenant(w.tenant.id, NOW + timedelta(seconds=60))
    assert (counts.errored, counts.suppressed, counts.raised) == (1, 1, 0)
    assert await _open(device_id=device.id) == []


# ---- vendor device silence follows the pull cadence ---------------------------------


async def test_vendor_device_silent_after_four_pull_intervals() -> None:
    """Behind a healthy feed, a vendor device that stops reporting goes silent after
    max(type threshold, (FAILURES_BEFORE_FEED_DOWN + 1) x pull interval): 1200 s here."""
    w = await _world()  # type threshold 180 s
    gateway, _ = await _vendor_gateway(w)
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(1200))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.raised, counts.ok) == (0, 0, 2)  # the feed and the device
    assert await _open(device_id=device.id) == []

    await _seen(device, _ago(1201))
    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.feeds_down, counts.raised) == (0, 1)
    [alarm] = await _open(device_id=device.id)
    assert alarm.kind == "silence"
    assert alarm.last_value == {"lastSeen": _ago(1201).isoformat(), "thresholdSeconds": 1200}


async def test_vendor_device_keeps_a_longer_type_threshold() -> None:
    w = await _world(stale_after=1500)  # longer than 4 pull intervals (1200 s)
    gateway, _ = await _vendor_gateway(w)
    device = await _device(w, 1, gateway)
    await _seen(device, _ago(1500))
    assert (await silence.sweep_tenant(w.tenant.id, NOW)).raised == 0
    await _seen(device, _ago(1501))
    assert (await silence.sweep_tenant(w.tenant.id, NOW)).raised == 1
    [alarm] = await _open(device_id=device.id)
    assert alarm.last_value["thresholdSeconds"] == 1500


# ---- physical gateways, and the list filter -------------------------------------------


async def test_physical_gateway_unaffected() -> None:
    w = await _world()
    physical = await _gateway(w)
    await _seen(await _device(w, 1, physical), _ago(900))
    await _heard(physical, _ago(900))
    # A vendor gateway with a healthy feed and a stale reception gets no gateway_silence.
    vendor, _ = await _vendor_gateway(w)
    behind_vendor = await _device(w, 2, vendor)
    await _seen(behind_vendor, _ago(VENDOR_SILENT))
    await _heard(vendor, _ago(900))

    counts = await silence.sweep_tenant(w.tenant.id, NOW)
    assert (counts.gateways_silent, counts.feeds_down, counts.suppressed) == (1, 0, 1)
    [alarm] = await _open(gateway_id=physical.id)
    assert alarm.kind == "gateway_silence"
    assert await _open(gateway_id=vendor.id) == []
    [device_alarm] = await _open(device_id=behind_vendor.id)
    assert device_alarm.kind == "silence"


async def test_alarm_list_filters_feed_failure_kind(client: httpx.AsyncClient) -> None:
    w = await _world()
    physical = await _gateway(w)
    await _device(w, 1, physical)
    await _heard(physical, _ago(900))
    vendor, _ = await _vendor_gateway(w)
    await _device(w, 2, vendor)
    await _markers(vendor, consecutive_pull_failures=3)
    await silence.sweep_tenant(w.tenant.id, NOW)
    user = await make_user("viewer@acme.example", tenant=w.tenant, role="viewer")
    viewer = auth_headers(user, w.tenant)

    async def kinds(**params: Any) -> list[tuple[str, str]]:
        r = await client.get("/api/v1/alarms", params=params, headers=viewer)
        assert r.status_code == 200, r.text
        return [(i["kind"], i["target"]["id"]) for i in r.json()["items"]]

    assert await kinds(kind="feed_failure") == [("feed_failure", str(vendor.id))]
    assert await kinds(kind="gateway_silence") == [("gateway_silence", str(physical.id))]
    assert len(await kinds()) == 2
