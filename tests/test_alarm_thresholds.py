"""Threshold alarms: evaluated against the latest values after every ingest, on both lanes,
again when a type's rules or channels change, and cleared when a device leaves service."""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.alarms.rules import AlarmRuleSpec
from sentrel.alarms.thresholds import _usable_rules, _value
from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import ChannelSpec
from sentrel.db.session import system_session
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Zone
from sentrel.telemetry.decoders import encode_coldroom_v1
from sentrel.telemetry.models import LatestRow
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    DEFAULT_CHANNELS,
    make_device,
    make_device_type,
    make_gateway,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)
from tests.test_broker_push import envelope, push

API = "/api/v1"
TIMEOUT = 10  # seconds; a safety net only
TOO_WARM = {"key": "too_warm", "condition": "air.temperature > 8", "severity": "major"}
DOOR_OPEN = {"key": "door_open", "condition": "door.open == true", "severity": "minor"}
DEFROST = {"key": "defrost", "condition": "compressor.state == 3", "severity": "critical"}
CHANNELS = [*DEFAULT_CHANNELS, {"key": "compressor.state", "dataType": "integer", "unit": None}]


@dataclass
class World:
    tenant: Tenant
    zone: Zone
    gateway: Gateway
    device_type: DeviceType
    device: Device
    key: dict[str, str]


async def _set_rules(device_type: DeviceType, rules: list[dict[str, Any]]) -> None:
    async with system_session() as s:
        await s.execute(
            update(DeviceType).where(DeviceType.id == device_type.id).values(alarm_rules=rules)
        )


async def _world(
    rules: list[dict[str, Any]] | None = None, decoder: str = "passthrough", slug: str = "acme"
) -> World:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    zone = await make_zone(site)
    device_type = await make_device_type(tenant, channels=CHANNELS, decoder=decoder)
    await _set_rules(device_type, rules if rules is not None else [TOO_WARM])
    gateway = await make_gateway(site, hardware_id=f"gw-{slug}")
    device = await make_device(zone, device_type, gateway=gateway)
    _, key = await make_service_key(tenant, scopes=("telemetry:write",))
    return World(tenant, zone, gateway, device_type, device, {"Authorization": f"Bearer {key}"})


async def _another_device(w: World, n: int) -> Device:
    return await make_device(w.zone, w.device_type, f"dev-{n}", f"Device {n}", gateway=w.gateway)


def _ts(minutes: float) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()


async def _ingest(
    client: httpx.AsyncClient,
    w: World,
    readings: dict[str, Any],
    minutes_ago: float = 1,
    device: Device | None = None,
) -> dict[str, Any]:
    target = device or w.device
    body = {"samples": [{"ts": _ts(minutes_ago), "readings": readings}]}
    r = await client.post(f"{API}/devices/{target.id}/telemetry", json=body, headers=w.key)
    assert r.status_code == 200, r.text
    result: dict[str, Any] = r.json()
    return result


async def _alarms(conn: AsyncConnection, device_id: uuid.UUID) -> list[Any]:
    result = await conn.execute(
        text("select * from alarms where device_id = :d order by raised_at, created_at"),
        {"d": device_id},
    )
    return list(result.mappings())


def _open(rows: list[Any]) -> list[Any]:
    return [r for r in rows if r["status"] != "cleared"]


async def _admin(tenant: Tenant) -> dict[str, str]:
    user = await make_user(f"admin@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(user, tenant)


async def test_reading_over_threshold_raises(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=2)
    rows = await _alarms(owner_conn, w.device.id)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "active"
    assert row["kind"] == "threshold"
    assert row["rule_key"] == "threshold:too_warm"
    assert row["severity"] == "major"
    assert row["condition"] == "air.temperature > 8"
    assert row["tenant_id"] == w.tenant.id
    value = row["last_value"]
    assert value["channel"] == "air.temperature"
    assert value["value"] == 9.5
    assert datetime.fromisoformat(value["ts"]) < datetime.now(UTC)


async def test_second_reading_touches_not_duplicates(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=2)
    first = (await _alarms(owner_conn, w.device.id))[0]
    await _ingest(client, w, {"air.temperature": 11.0}, minutes_ago=1)
    rows = await _alarms(owner_conn, w.device.id)
    assert len(rows) == 1
    assert rows[0]["id"] == first["id"]
    assert rows[0]["raised_at"] == first["raised_at"]
    assert rows[0]["last_value"]["value"] == 11.0
    assert rows[0]["last_evaluated_at"] > first["last_evaluated_at"]


async def test_recovery_clears_with_reason_recovered(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=2)
    await _ingest(client, w, {"air.temperature": 4.0}, minutes_ago=1)
    rows = await _alarms(owner_conn, w.device.id)
    assert len(rows) == 1
    assert rows[0]["status"] == "cleared"
    assert rows[0]["clear_reason"] == "recovered"
    assert rows[0]["cleared_by"] is None


async def test_older_reading_does_not_reraise_cleared_alarm(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=5)
    await _ingest(client, w, {"air.temperature": 4.0}, minutes_ago=1)
    result = await _ingest(client, w, {"air.temperature": 12.0}, minutes_ago=3)
    assert result["accepted"] == 1
    assert _open(await _alarms(owner_conn, w.device.id)) == []


async def test_older_reading_does_not_clear_active_alarm(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=1)
    result = await _ingest(client, w, {"air.temperature": 4.0}, minutes_ago=3)
    assert result["accepted"] == 1
    rows = await _alarms(owner_conn, w.device.id)
    assert [r["status"] for r in rows] == ["active"]
    assert rows[0]["last_value"]["value"] == 9.5


async def test_resent_batch_changes_nothing(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    body = {"samples": [{"ts": _ts(1), "readings": {"air.temperature": 9.5}}]}
    url = f"{API}/devices/{w.device.id}/telemetry"
    assert (await client.post(url, json=body, headers=w.key)).json()["accepted"] == 1
    before = await _alarms(owner_conn, w.device.id)
    again = await client.post(url, json=body, headers=w.key)
    assert again.json()["accepted"] == 0
    assert await _alarms(owner_conn, w.device.id) == before


async def test_boolean_rule_door_open(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world([DOOR_OPEN])
    await _ingest(client, w, {"door.open": False}, minutes_ago=3)
    assert await _alarms(owner_conn, w.device.id) == []
    await _ingest(client, w, {"door.open": True}, minutes_ago=2)
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["rule_key"], r["status"]) for r in rows] == [("threshold:door_open", "active")]
    assert rows[0]["last_value"]["value"] is True
    await _ingest(client, w, {"door.open": False}, minutes_ago=1)
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["status"], r["clear_reason"]) for r in rows] == [("cleared", "recovered")]


async def test_integer_equality_rule(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world([DEFROST])
    await _ingest(client, w, {"compressor.state": 2}, minutes_ago=3)
    assert await _alarms(owner_conn, w.device.id) == []
    await _ingest(client, w, {"compressor.state": 3}, minutes_ago=2)
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["rule_key"], r["status"]) for r in rows] == [("threshold:defrost", "active")]
    assert rows[0]["severity"] == "critical"
    assert rows[0]["last_value"]["value"] == 3
    await _ingest(client, w, {"compressor.state": 4}, minutes_ago=1)
    assert _open(await _alarms(owner_conn, w.device.id)) == []


async def test_no_latest_value_neither_raises_nor_clears(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world([TOO_WARM, DOOR_OPEN])
    await _ingest(client, w, {"door.open": True}, minutes_ago=2)
    rows = await _alarms(owner_conn, w.device.id)
    assert [r["rule_key"] for r in rows] == ["threshold:door_open"]
    # An open too_warm alarm with no latest temperature behind it stays as it is.
    await owner_conn.execute(
        text(
            "insert into alarms (id, tenant_id, device_id, rule_key, kind, severity, status, "
            "condition, raised_at, last_evaluated_at) values (gen_random_uuid(), :t, :d, "
            "'threshold:too_warm', 'threshold', 'major', 'active', 'air.temperature > 8', "
            "now(), now())"
        ),
        {"t": w.tenant.id, "d": w.device.id},
    )
    await _ingest(client, w, {"door.open": True}, minutes_ago=1)
    rows = await _alarms(owner_conn, w.device.id)
    assert sorted((r["rule_key"], r["status"]) for r in rows) == [
        ("threshold:door_open", "active"),
        ("threshold:too_warm", "active"),
    ]


async def test_push_lane_raises_alarm(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(tenant, decoder="coldroom_v1")
    await _set_rules(device_type, [TOO_WARM, DOOR_OPEN])
    device = await make_device(zone, device_type, gateway=gateway)
    payload = encode_coldroom_v1(temperature=12.25, humidity=60.0, door_open=False)
    r = await push(client, envelope(gateway.id, "dev-1", payload))
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "stored"
    rows = await _alarms(owner_conn, device.id)
    assert [(r["rule_key"], r["status"]) for r in rows] == [("threshold:too_warm", "active")]
    assert rows[0]["last_value"]["value"] == 12.25


async def test_two_concurrent_ingests_end_consistent(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    for n in range(5):
        device = await _another_device(w, n + 2)
        over = _ingest(client, w, {"air.temperature": 15.0}, minutes_ago=2, device=device)
        within = _ingest(client, w, {"air.temperature": 3.0}, minutes_ago=1, device=device)
        pair = (over, within) if n % 2 == 0 else (within, over)
        await asyncio.wait_for(asyncio.gather(*pair), TIMEOUT)
        latest = await owner_conn.scalar(
            text(
                "select val_num from telemetry_latest "
                "where device_id = :d and channel_key = 'air.temperature'"
            ),
            {"d": device.id},
        )
        assert latest == 3.0
        assert _open(await _alarms(owner_conn, device.id)) == []


async def test_rule_removed_clears_open_alarm(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world([TOO_WARM, DOOR_OPEN])
    await _ingest(client, w, {"air.temperature": 9.5, "door.open": True})
    assert len(_open(await _alarms(owner_conn, w.device.id))) == 2
    r = await client.patch(
        f"{API}/device-types/{w.device_type.id}",
        json={"alarmRules": [DOOR_OPEN]},
        headers=await _admin(w.tenant),
    )
    assert r.status_code == 200, r.text
    rows = {r["rule_key"]: r for r in await _alarms(owner_conn, w.device.id)}
    assert rows["threshold:too_warm"]["status"] == "cleared"
    assert rows["threshold:too_warm"]["clear_reason"] == "rule_removed"
    assert rows["threshold:door_open"]["status"] == "active"


async def test_threshold_change_reevaluates_immediately(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 10.0})
    assert [r["status"] for r in await _alarms(owner_conn, w.device.id)] == ["active"]
    higher = {**TOO_WARM, "condition": "air.temperature > 20"}
    r = await client.patch(
        f"{API}/device-types/{w.device_type.id}",
        json={"alarmRules": [higher]},
        headers=await _admin(w.tenant),
    )
    assert r.status_code == 200, r.text
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["status"], r["clear_reason"]) for r in rows] == [("cleared", "recovered")]
    # And back down: the PATCH raises at once from the stored latest value.
    r = await client.patch(
        f"{API}/device-types/{w.device_type.id}",
        json={"alarmRules": [TOO_WARM]},
        headers=await _admin_again(w.tenant),
    )
    assert r.status_code == 200, r.text
    assert [r["status"] for r in _open(await _alarms(owner_conn, w.device.id))] == ["active"]


async def _admin_again(tenant: Tenant) -> dict[str, str]:
    user = await make_user(f"admin2@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(user, tenant)


async def test_not_in_service_clears_and_suppresses(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=5)
    admin = await _admin(w.tenant)
    url = f"{API}/devices/{w.device.id}"
    r = await client.patch(url, json={"inService": False}, headers=admin)
    assert r.status_code == 200, r.text
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["status"], r["clear_reason"]) for r in rows] == [("cleared", "not_in_service")]

    await _ingest(client, w, {"air.temperature": 12.0}, minutes_ago=4)
    assert len(await _alarms(owner_conn, w.device.id)) == 1

    r = await client.patch(url, json={"inService": True}, headers=admin)
    assert r.status_code == 200, r.text
    await _ingest(client, w, {"air.temperature": 13.0}, minutes_ago=3)
    rows = await _alarms(owner_conn, w.device.id)
    assert [r["status"] for r in rows] == ["cleared", "active"]


async def test_shelved_alarm_cleared_on_recovery(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=2)
    await owner_conn.execute(
        text(
            "update alarms set status = 'shelved', shelved_at = now(), "
            "shelved_until = now() + interval '1 hour', shelved_by = :u where device_id = :d"
        ),
        {"u": uuid.uuid4(), "d": w.device.id},
    )
    await _ingest(client, w, {"air.temperature": 3.0}, minutes_ago=1)
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["status"], r["clear_reason"]) for r in rows] == [("cleared", "recovered")]


async def test_ingest_with_all_readings_dropped_does_not_evaluate(
    client: httpx.AsyncClient, app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    # Hold the device's alarm lock elsewhere: an ingest that took it would block until timeout.
    async with app_engine.connect() as holder, holder.begin():
        await holder.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"alarm:{w.device.id}"},
        )
        result = await asyncio.wait_for(
            _ingest(client, w, {"nope": 1, "air.temperature": "hot"}), TIMEOUT
        )
    assert result["accepted"] == 0
    assert len(result["dropped"]) == 2
    assert await _alarms(owner_conn, w.device.id) == []


async def test_threshold_change_while_alarming_refreshes_condition(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 10.0})
    lower = {**TOO_WARM, "condition": "air.temperature > 5"}
    r = await client.patch(
        f"{API}/device-types/{w.device_type.id}",
        json={"alarmRules": [lower]},
        headers=await _admin(w.tenant),
    )
    assert r.status_code == 200, r.text
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["status"], r["condition"]) for r in rows] == [("active", "air.temperature > 5")]


async def test_rule_retargeted_to_unreported_channel_clears_old_alarm(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world()
    await _ingest(client, w, {"air.temperature": 10.0})
    retargeted = {**TOO_WARM, "condition": "air.humidity > 90"}
    r = await client.patch(
        f"{API}/device-types/{w.device_type.id}",
        json={"alarmRules": [retargeted]},
        headers=await _admin(w.tenant),
    )
    assert r.status_code == 200, r.text
    rows = await _alarms(owner_conn, w.device.id)
    assert [(r["status"], r["clear_reason"]) for r in rows] == [("cleared", "rule_removed")]
    # The retargeted rule raises afresh once its channel reports.
    await _ingest(client, w, {"air.humidity": 95.0})
    rows = _open(await _alarms(owner_conn, w.device.id))
    assert [(r["status"], r["condition"]) for r in rows] == [("active", "air.humidity > 90")]


def test_value_agrees_with_telemetry_reader_on_integer_channels() -> None:
    """A non-integral number under an integer channel is no value, as the telemetry API reads it."""
    rule = _usable_rules(
        [AlarmRuleSpec(key="r", condition="compressor.state > 2")],
        [ChannelSpec(key="compressor.state", data_type="integer")],
    )[0]

    def row(val: float) -> LatestRow:
        return LatestRow(channel_key="compressor.state", ts=datetime.now(UTC), val_num=val)

    assert _value(rule, row(3.5)) is None
    assert _value(rule, row(float("inf"))) is None
    assert _value(rule, row(3.0)) == 3 and isinstance(_value(rule, row(3.0)), int)
