"""Findings from the phase 2 review, each pinned before its fix."""

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.backfill import hourly_rows
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session, tenant_session
from sentrel.simulator import DEFROST_KEY, SimDevice, device_readings, energy_at
from sentrel.telemetry import aggregate as aggregate_module
from sentrel.telemetry.ingest import Sample, ingest_samples
from sentrel.telemetry.models import TelemetryRow
from tests.conftest import CliRunner, auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

PASSWORD = "seed-password-for-tests"
NOW = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)


def _sim(**over: object) -> SimDevice:
    base: dict[str, object] = {
        "externalId": "eastgate-f1-rc",
        "decoder": "passthrough",
        "channels": [],
    }
    base.update(over)
    return SimDevice.model_validate(base)


# ---- I1: Eastgate's schedule runs, and defrost is quiet unless told ------------------------


async def test_eastgate_is_armed_so_its_schedule_sends(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0
    locked = (
        await owner_conn.execute(text("select write_locked from sites where slug = 'eastgate'"))
    ).scalar_one()
    assert locked is False


def test_defrost_reads_false_unless_a_command_or_incident_sets_it() -> None:
    controller = _sim(channels=[{"key": DEFROST_KEY, "dataType": "boolean"}])
    state: dict[str, Any] = {}
    rng = random.Random(7)
    seen = set()
    for minute in range(0, 720):
        readings = device_readings(controller, state, rng, now=NOW + timedelta(minutes=minute))
        seen.add(readings[DEFROST_KEY])
        state = dict(readings)
    assert seen == {False}


# ---- I2, M5: backfill and live agree --------------------------------------------------------


def test_backfilled_temperatures_follow_the_live_model() -> None:
    from uuid import uuid4

    from sentrel.simulator import NUMBER_SPREAD, number_base

    devices = [(uuid4(), uuid4(), "eastgate-f1-rs-01", ["air.temperature"], "Freezer 1")]
    rows = [
        r for batch in hourly_rows(devices, NOW - timedelta(days=1), NOW, now=NOW) for r in batch
    ]
    base = number_base("air.temperature")
    assert all(abs(float(r["val_num"]) - base) <= NUMBER_SPREAD + 1e-9 for r in rows)  # type: ignore[arg-type]


def test_a_meters_power_averages_what_its_energy_grows_by() -> None:
    meter = _sim(externalId="eastgate-f1-meter", channels=[{"key": "power", "dataType": "number"}])
    powers = [
        float(device_readings(meter, {}, random.Random(m), now=NOW + timedelta(minutes=m))["power"])  # type: ignore[arg-type]
        for m in range(0, 600)
    ]
    mean_kw = sum(powers) / len(powers) / 1000
    grown = energy_at("eastgate-f1-meter", NOW + timedelta(hours=10)) - energy_at(
        "eastgate-f1-meter", NOW
    )
    assert mean_kw == pytest.approx(grown / 10, rel=0.1)


def test_a_meters_compressor_reading_follows_its_power() -> None:
    meter = _sim(
        externalId="eastgate-f1-meter",
        channels=[
            {"key": "power", "dataType": "number"},
            {"key": "compressor.running", "dataType": "boolean"},
        ],
    )
    for m in range(0, 60):
        r = device_readings(meter, {}, random.Random(m), now=NOW + timedelta(minutes=m))
        assert r["compressor.running"] is (float(r["power"]) > 1000)  # type: ignore[arg-type]


# ---- I3: the cadence read leaves backfilled history out -------------------------------------


async def test_backfilled_rows_do_not_count_as_gaps(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    zone = await make_zone(await make_site(tenant))
    probe_type = await make_device_type(tenant)
    async with system_session() as s:
        await s.execute(
            update(DeviceType)
            .where(DeviceType.id == probe_type.id)
            .values(reporting_interval_seconds=30)
        )
    device = await make_device(zone, probe_type)
    now = datetime.now(UTC).replace(microsecond=0)
    async with tenant_session(tenant.id) as db:
        await ingest_samples(
            db,
            device=device,
            samples=[
                Sample(ts=now - timedelta(seconds=30 * i), readings={"air.temperature": 3.5})
                for i in range(1, 60)
            ],
            now=now,
        )
    async with system_session() as s:  # an hour a row for two days, written later: a backfill
        for h in range(2, 50):
            s.add(
                TelemetryRow(
                    tenant_id=tenant.id,
                    device_id=device.id,
                    channel_key="air.temperature",
                    ts=now - timedelta(hours=h),
                    val_num=3.5,
                    received_at=now,
                )
            )
    viewer = await make_user("v@acme.example", tenant=tenant, role="viewer")
    body = (
        await client.get(
            f"/api/v1/device-types/{probe_type.id}/cadence",
            params={"days": 7},
            headers=auth_headers(viewer, tenant),
        )
    ).json()
    assert (body["medianGapSeconds"], body["p95GapSeconds"]) == (30, 30)


# ---- I4: the aggregate is bounded -----------------------------------------------------------


async def test_an_aggregate_too_large_to_answer_is_refused(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant, timezone="Europe/London")
    zone = await make_zone(site)
    probe_type = await make_device_type(tenant)
    for i in range(3):
        await make_device(zone, probe_type, external_id=f"p{i}", name=f"P{i}")
    viewer = await make_user("v@acme.example", tenant=tenant, role="viewer")
    monkeypatch.setattr(aggregate_module, "MAX_POINTS", 50)
    r = await client.get(
        f"/api/v1/sites/{site.id}/telemetry/aggregate",
        params={
            "channel": "air.temperature",
            "bucket": "hour",
            "fn": "avg",
            "from": "2026-11-01T00:00:00Z",
            "to": "2026-11-02T00:00:00Z",
        },
        headers=auth_headers(viewer, tenant),
    )
    assert r.status_code == 422, r.text
    assert "narrow" in r.text


# ---- M2: a reset to a negative value is not negative growth ---------------------------------


async def test_growth_is_never_negative_even_for_a_negative_reading(
    client: httpx.AsyncClient,
) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant, timezone="Europe/London")
    zone = await make_zone(site)
    meter_type = await make_device_type(
        tenant, channels=[{"key": "energy.total", "dataType": "number"}]
    )
    meter = await make_device(zone, meter_type)
    base = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    async with tenant_session(tenant.id) as db:
        await ingest_samples(
            db,
            device=meter,
            samples=[
                Sample(ts=base + timedelta(minutes=m), readings={"energy.total": v})
                for m, v in ((5, 110.0), (20, -5.0))
            ],
            now=datetime.now(UTC),
        )
    viewer = await make_user("v@acme.example", tenant=tenant, role="viewer")
    r = await client.get(
        f"/api/v1/sites/{site.id}/telemetry/aggregate",
        params={
            "channel": "energy.total",
            "bucket": "hour",
            "fn": "growth",
            "from": base.isoformat(),
            "to": (base + timedelta(hours=1)).isoformat(),
        },
        headers=auth_headers(viewer, tenant),
    )
    [point] = r.json()["series"][0]["points"]
    assert point["value"] >= 0


# ---- M3: a note is never dropped silently ---------------------------------------------------


async def test_a_note_on_a_patch_that_changes_nothing_is_refused(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    device = await make_device(
        await make_zone(await make_site(tenant)), await make_device_type(tenant)
    )
    admin = await make_user("a@acme.example", tenant=tenant, role="admin")
    h = auth_headers(admin, tenant)
    r = await client.patch(
        f"/api/v1/devices/{device.id}", json={"inService": True, "note": "already in"}, headers=h
    )
    assert r.status_code == 422
    assert "changes nothing" in r.text


# ---- M4: a channel key with a NUL is refused, not a 500 -------------------------------------


async def test_unstorable_channel_keys_are_refused(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    device = await make_device(await make_zone(site), await make_device_type(tenant))
    admin = await make_user("a@acme.example", tenant=tenant, role="admin")
    h = auth_headers(admin, tenant)
    assert (
        await client.put(
            f"/api/v1/devices/{device.id}/flags/a%00b", json={"state": "faulty"}, headers=h
        )
    ).status_code == 422
    assert (
        await client.delete(f"/api/v1/devices/{device.id}/flags/a%00b", headers=h)
    ).status_code == 422
    agg = await client.get(
        f"/api/v1/sites/{site.id}/telemetry/aggregate",
        params={
            "channel": "a\x00b",
            "bucket": "hour",
            "fn": "avg",
            "from": "2026-11-01T00:00:00Z",
            "to": "2026-11-02T00:00:00Z",
        },
        headers=h,
    )
    assert agg.status_code == 422


# ---- M6, M7: the incidents never hide in the schedule; the rate counts every device ---------


async def test_the_off_schedule_defrost_never_falls_in_a_scheduled_window(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sentrel.scenarios import ScheduledScenario

    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    path = tmp_path / "sim.json"
    assert (
        await cli_runner.invoke(["seed", "--eastgate", "--simulator-config", str(path)])
    ).exit_code == 0
    config = json.loads(path.read_text(encoding="utf-8"))
    runs = [
        ScheduledScenario.model_validate(s)
        for s in config["scenarios"]
        if s["name"] == "defrost-off-schedule"
    ]
    assert runs
    for zone_offset in (0, 1):  # GMT and BST
        for minute in range(0, 1440):
            at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minute)
            if any(r.due(at) for r in runs):
                local = (at.hour + zone_offset) % 24 * 60 + at.minute
                for start in (6 * 60, 18 * 60):  # the scheduled windows, 30 minutes each
                    for d in range(max(r.duration_minutes for r in runs)):
                        assert not (start <= (local + d) % 1440 < start + 30)
    per_second = sum(
        1 / (d.get("everySeconds") or 5)
        for g in config["gateways"]
        for d in g["devices"]
        if not d.get("quiet")
    )
    assert per_second < 20
