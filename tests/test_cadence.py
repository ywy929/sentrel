"""A type's observed reporting cadence, and how a proposed threshold would grade its devices;
and the status read's per-device threshold, its source, type, plan point and flags."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import update

from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device
from sentrel.telemetry.ingest import Sample, ingest_samples
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"


async def _ingest(device: Device, times: list[datetime]) -> None:
    async with tenant_session(device.tenant_id) as db:
        result = await ingest_samples(
            db,
            device=device,
            samples=[Sample(ts=t, readings={"air.temperature": -18.0}) for t in times],
            now=datetime.now(UTC),
        )
    assert not result.dropped, result.dropped


async def _type_with(tenant: Any, *, interval: int | None, stale_after: int | None) -> DeviceType:
    device_type = await make_device_type(tenant, name=f"Probe {interval}/{stale_after}")
    async with system_session() as s:
        await s.execute(
            update(DeviceType)
            .where(DeviceType.id == device_type.id)
            .values(reporting_interval_seconds=interval, stale_after_seconds=stale_after)
        )
    return device_type


async def _world() -> tuple[Any, Any, DeviceType, list[Device], dict[str, str]]:
    tenant = await make_tenant("acme")
    site = await make_site(tenant, timezone="Europe/London")
    zone = await make_zone(site)
    probe = await _type_with(tenant, interval=60, stale_after=None)
    devices = [
        await make_device(zone, probe, external_id=f"p{i}", name=f"Probe {i}") for i in range(3)
    ]
    viewer = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    return tenant, site, probe, devices, auth_headers(viewer, tenant)


async def test_the_observed_gaps_and_who_is_silent_now(client: httpx.AsyncClient) -> None:
    _, _, probe, (a, b, c), h = await _world()
    now = datetime.now(UTC).replace(microsecond=0)
    await _ingest(a, [now - timedelta(minutes=m) for m in range(30, 0, -1)])  # every 60 s, fresh
    await _ingest(
        b, [now - timedelta(minutes=m) for m in range(60, 40, -2)]
    )  # every 120 s, silent for 40 min
    # c has never reported
    r = await client.get(f"{API}/device-types/{probe.id}/cadence", params={"days": 7}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["days"] == 7
    assert body["devices"] == 3
    assert body["medianGapSeconds"] == 60
    assert body["p95GapSeconds"] == 120
    assert body["current"] == {
        "intervalSeconds": 60,
        "staleAfterSeconds": None,
        "thresholdSeconds": 180,
        "reporting": 1,
        "overdue": 1,
        "neverReported": 1,
    }
    assert body["proposed"] is None


async def test_a_proposed_threshold_regrades_the_devices(client: httpx.AsyncClient) -> None:
    _, _, probe, (a, b, _), h = await _world()
    now = datetime.now(UTC).replace(microsecond=0)
    await _ingest(a, [now - timedelta(minutes=5)])
    await _ingest(b, [now - timedelta(minutes=50)])
    r = await client.get(
        f"{API}/device-types/{probe.id}/cadence",
        params={"days": 1, "proposedStaleAfter": 3600},
        headers=h,
    )
    body = r.json()
    assert (body["current"]["reporting"], body["current"]["overdue"]) == (0, 2)
    assert body["proposed"] == {
        "staleAfterSeconds": 3600,
        "reporting": 2,
        "overdue": 0,
        "neverReported": 1,
    }


async def test_out_of_service_devices_are_left_out(client: httpx.AsyncClient) -> None:
    _, _, probe, (a, _, _), h = await _world()
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == a.id).values(in_service=False))
    body = (await client.get(f"{API}/device-types/{probe.id}/cadence", headers=h)).json()
    assert body["devices"] == 2


async def test_no_readings_means_no_gaps_not_zero(client: httpx.AsyncClient) -> None:
    _, _, probe, _, h = await _world()
    body = (await client.get(f"{API}/device-types/{probe.id}/cadence", headers=h)).json()
    assert (body["medianGapSeconds"], body["p95GapSeconds"]) == (None, None)


async def test_the_window_and_the_proposal_are_checked(client: httpx.AsyncClient) -> None:
    _, _, probe, _, h = await _world()
    url = f"{API}/device-types/{probe.id}/cadence"
    assert (await client.get(url, params={"days": 0}, headers=h)).status_code == 422
    assert (await client.get(url, params={"days": 31}, headers=h)).status_code == 422
    assert (await client.get(url, params={"proposedStaleAfter": 0}, headers=h)).status_code == 422


async def test_another_tenants_type_is_404(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    _, _, probe, _, _ = await _world()
    assert (await client_b.get(f"{API}/device-types/{probe.id}/cadence")).status_code == 404


async def test_the_status_read_carries_the_threshold_its_source_and_the_device(
    client: httpx.AsyncClient,
) -> None:
    tenant, site, probe, (a, _, _), h = await _world()
    stale = await _type_with(tenant, interval=60, stale_after=900)
    camera = await _type_with(tenant, interval=None, stale_after=None)
    zone = await make_zone(site, "Dock 1")
    d = await make_device(zone, stale, external_id="s1", name="Stale-after")
    cam = await make_device(zone, camera, external_id="cam", name="Camera")
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == a.id).values(plan={"x": 3.0, "y": 4.0}))
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    await client.put(
        f"{API}/devices/{a.id}/flags/air.temperature",
        json={"state": "faulty", "note": "cut"},
        headers=auth_headers(admin, tenant),
    )
    body = (await client.get(f"{API}/sites/{site.id}/status", headers=h)).json()
    by_id = {row["id"]: row for row in body["devices"]}
    assert {
        k: by_id[str(a.id)][k]
        for k in ("typeId", "plan", "intervalSeconds", "thresholdSeconds", "thresholdFrom")
    } == {
        "typeId": str(probe.id),
        "plan": {"x": 3.0, "y": 4.0},
        "intervalSeconds": 60,
        "thresholdSeconds": 180,
        "thresholdFrom": "interval",
    }
    assert [(f["channelKey"], f["state"]) for f in by_id[str(a.id)]["flags"]] == [
        ("air.temperature", "faulty")
    ]
    assert (by_id[str(d.id)]["thresholdSeconds"], by_id[str(d.id)]["thresholdFrom"]) == (
        900,
        "type",
    )
    assert (by_id[str(cam.id)]["thresholdSeconds"], by_id[str(cam.id)]["thresholdFrom"]) == (
        None,
        None,
    )


def test_a_vendor_feed_widens_the_threshold_and_says_so() -> None:
    from types import SimpleNamespace

    from sentrel.devices.liveness import threshold_in_force

    def row(interval: int | None, stale: int | None, pull: int | None) -> SimpleNamespace:
        return SimpleNamespace(
            reporting_interval_seconds=interval,
            stale_after_seconds=stale,
            pull_interval_seconds=pull,
        )

    assert threshold_in_force(row(60, None, None)) == (180, "interval")
    assert threshold_in_force(row(60, 900, None)) == (900, "type")
    seconds, source = threshold_in_force(row(60, None, 600))
    assert source == "vendor_feed" and seconds is not None and seconds > 180
    assert threshold_in_force(row(None, None, 600)) == (None, None)
