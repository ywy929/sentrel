"""Telemetry reads: latest, history, bulk latest."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.db.session import tenant_session
from sentrel.devices.models import Device
from sentrel.telemetry.ingest import Sample, ingest_samples
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

DEVICES = "/api/v1/devices"
BULK = "/api/v1/telemetry/latest"
CHANNELS: list[dict[str, object]] = [
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "count", "dataType": "integer", "unit": None},
    {"key": "door.open", "dataType": "boolean", "unit": None},
    {"key": "label", "dataType": "string", "unit": None},
]


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


async def _setup(slug: str = "acme") -> tuple[Tenant, Device, dict[str, str]]:
    tenant = await make_tenant(slug)
    zone = await make_zone(await make_site(tenant))
    device = await make_device(zone, await make_device_type(tenant, channels=CHANNELS))
    viewer = await make_user(f"viewer@{slug}.example", tenant=tenant, role="viewer")
    return tenant, device, auth_headers(viewer, tenant)


async def _ingest(device: Device, samples: list[tuple[datetime, dict[str, Any]]]) -> None:
    async with tenant_session(device.tenant_id) as db:
        await ingest_samples(
            db,
            device=device,
            samples=[Sample(ts=ts, readings=r) for ts, r in samples],
            now=datetime.now(UTC),
        )


def _q(ts: datetime) -> str:
    return quote(ts.isoformat(), safe="")


def _history_url(device: Device, start: datetime, end: datetime | None = None, **extra: Any) -> str:
    url = f"{DEVICES}/{device.id}/telemetry?key=air.temperature&from={_q(start)}"
    if end is not None:
        url += f"&to={_q(end)}"
    for k, v in extra.items():
        url += f"&{k}={v}"
    return url


async def test_latest_shows_every_channel_with_nulls_for_silent_ones(
    client: httpx.AsyncClient,
) -> None:
    _, device, headers = await _setup()
    ts = _now() - timedelta(minutes=1)
    await _ingest(device, [(ts, {"air.temperature": 4.5})])
    r = await client.get(f"{DEVICES}/{device.id}/telemetry/latest", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deviceId"] == str(device.id)
    readings = body["readings"]
    assert [x["key"] for x in readings] == ["air.temperature", "count", "door.open", "label"]
    first = readings[0]
    assert first["value"] == 4.5
    assert first["unit"] == "°C"
    assert first["dataType"] == "number"
    assert datetime.fromisoformat(first["ts"]) == ts
    for silent in readings[1:]:
        assert silent["ts"] is None
        assert silent["value"] is None


async def test_latest_values_have_their_declared_types(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    ts = _now() - timedelta(minutes=1)
    await _ingest(
        device,
        [(ts, {"air.temperature": 3, "count": 7, "door.open": True, "label": "ok"})],
    )
    r = await client.get(f"{DEVICES}/{device.id}/telemetry/latest", headers=headers)
    values = {x["key"]: x["value"] for x in r.json()["readings"]}
    assert values == {"air.temperature": 3.0, "count": 7, "door.open": True, "label": "ok"}
    assert type(values["count"]) is int
    assert type(values["door.open"]) is bool


async def test_latest_hides_channel_removed_from_type(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, device, headers = await _setup()
    await _ingest(device, [(_now() - timedelta(minutes=1), {"label": "x", "count": 1})])
    await owner_conn.execute(
        text("delete from channels where device_id = :d and key = 'label'"), {"d": device.id}
    )
    await owner_conn.commit()
    r = await client.get(f"{DEVICES}/{device.id}/telemetry/latest", headers=headers)
    assert [x["key"] for x in r.json()["readings"]] == ["air.temperature", "count", "door.open"]
    bulk = await client.get(f"{BULK}?deviceId={device.id}", headers=headers)
    assert "label" not in [x["key"] for x in bulk.json()["items"][0]["readings"]]


async def test_history_pages_cover_range_exactly_once(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    base = _now() - timedelta(hours=2)
    points = [base + timedelta(minutes=i) for i in range(7)]
    await _ingest(device, [(t, {"air.temperature": float(i)}) for i, t in enumerate(points)])
    start, end = base - timedelta(minutes=1), base + timedelta(hours=1)
    seen: list[float] = []
    sizes: list[int] = []
    cursor: str | None = None
    while True:
        url = _history_url(device, start, end, limit=3)
        if cursor:
            url += f"&cursor={cursor}"
        r = await client.get(url, headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        sizes.append(len(body["items"]))
        seen += [i["value"] for i in body["items"]]
        cursor = body["nextCursor"]
        if cursor is None:
            break
    assert sizes == [3, 3, 1]
    assert seen == [float(i) for i in range(7)]


async def test_history_bounds_and_errors(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    now = _now()
    r = await client.get(_history_url(device, now - timedelta(days=32), now), headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "range_too_large")
    r = await client.get(_history_url(device, now, now), headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_range")
    r = await client.get(_history_url(device, now, now - timedelta(hours=1)), headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_range")
    r = await client.get(f"{DEVICES}/{device.id}/telemetry?key=air.temperature", headers=headers)
    assert r.status_code == 422
    naive = now.replace(tzinfo=None).isoformat()
    r = await client.get(
        f"{DEVICES}/{device.id}/telemetry?key=air.temperature&from={quote(naive)}", headers=headers
    )
    assert r.status_code == 422
    r = await client.get(
        f"{DEVICES}/{device.id}/telemetry?key=nope&from={_q(now - timedelta(hours=1))}",
        headers=headers,
    )
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")
    for bad in ("garbage", "!!!", "bm90LWEtZGF0ZQ=="):
        r = await client.get(
            _history_url(device, now - timedelta(hours=1), cursor=bad), headers=headers
        )
        assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_cursor"), bad
    for limit in (0, 1001):
        r = await client.get(
            _history_url(device, now - timedelta(hours=1), limit=limit), headers=headers
        )
        assert r.status_code == 422
    exact = await client.get(_history_url(device, now - timedelta(days=31), now), headers=headers)
    assert exact.status_code == 200


async def test_history_after_out_of_order_ingest_is_sorted(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    base = _now() - timedelta(hours=3)
    for minutes in (30, 10, 20):
        await _ingest(device, [(base + timedelta(minutes=minutes), {"air.temperature": minutes})])
    r = await client.get(_history_url(device, base, base + timedelta(hours=1)), headers=headers)
    assert [i["value"] for i in r.json()["items"]] == [10.0, 20.0, 30.0]
    stamps = [datetime.fromisoformat(i["ts"]) for i in r.json()["items"]]
    assert stamps == sorted(stamps)


async def test_bulk_latest_orders_items_and_reports_missing(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    zone = await make_zone(await make_site(tenant))
    device_type = await make_device_type(tenant, channels=CHANNELS)
    first = await make_device(zone, device_type, "dev-1")
    second = await make_device(zone, device_type, "dev-2")
    viewer = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    headers = auth_headers(viewer, tenant)
    await _ingest(first, [(_now() - timedelta(minutes=1), {"air.temperature": 1.5})])
    ghost = uuid.uuid4()
    url = f"{BULK}?deviceId={second.id}&deviceId={ghost}&deviceId={first.id}&deviceId={second.id}"
    r = await client.get(url, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["deviceId"] for i in body["items"]] == [str(second.id), str(first.id)]
    assert body["missing"] == [str(ghost)]
    assert body["items"][0]["readings"][0]["value"] is None
    assert body["items"][1]["readings"][0]["value"] == 1.5


async def test_bulk_latest_other_tenant_and_deleted_ids_are_missing_not_revealed(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant, mine, headers = await _setup("acme")
    _, theirs, _ = await _setup("borealis")
    zone = await make_zone(await make_site(tenant, slug="depot-south"))
    deleted = await make_device(zone, await make_device_type(tenant, "T2", CHANNELS), "dev-2")
    await owner_conn.execute(
        text("update devices set deleted_at = now() where id = :i"), {"i": deleted.id}
    )
    await owner_conn.commit()
    unknown = uuid.uuid4()
    url = f"{BULK}?deviceId={theirs.id}&deviceId={mine.id}&deviceId={deleted.id}&deviceId={unknown}"
    r = await client.get(url, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert [i["deviceId"] for i in body["items"]] == [str(mine.id)]
    assert body["missing"] == [str(theirs.id), str(deleted.id), str(unknown)]


async def test_bulk_latest_limits_are_422(client: httpx.AsyncClient) -> None:
    _, _, headers = await _setup()
    assert (await client.get(BULK, headers=headers)).status_code == 422
    ids = "&".join(f"deviceId={uuid.uuid4()}" for _ in range(101))
    assert (await client.get(f"{BULK}?{ids}", headers=headers)).status_code == 422
    assert (await client.get(f"{BULK}?deviceId=nope", headers=headers)).status_code == 422
    hundred = "&".join(f"deviceId={uuid.uuid4()}" for _ in range(100))
    assert (await client.get(f"{BULK}?{hundred}", headers=headers)).status_code == 200


async def test_viewer_can_read_telemetry(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    now = _now()
    for url in (
        f"{DEVICES}/{device.id}/telemetry/latest",
        _history_url(device, now - timedelta(hours=1), now),
        f"{BULK}?deviceId={device.id}",
    ):
        assert (await client.get(url, headers=headers)).status_code == 200, url


async def test_other_tenants_device_is_404_on_latest_and_history(
    client: httpx.AsyncClient,
) -> None:
    _, _, headers = await _setup("acme")
    _, theirs, _ = await _setup("borealis")
    now = _now()
    for url in (
        f"{DEVICES}/{theirs.id}/telemetry/latest",
        _history_url(theirs, now - timedelta(hours=1), now),
        f"{DEVICES}/{uuid.uuid4()}/telemetry/latest",
    ):
        r = await client.get(url, headers=headers)
        assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found"), url


async def test_latest_orders_channels_by_codepoint_whatever_the_collation(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    """Readings are sorted by key codepoint, as DeviceOut sorts channels, not by the database's
    collation. The test container's default collation already sorts like C, so the key column
    is switched to an ICU collation (punctuation before digits before letters) for the test."""
    keys = ["a_b", "a1", "a.b", "ab"]
    tenant = await make_tenant("acme")
    zone = await make_zone(await make_site(tenant))
    channels: list[dict[str, object]] = [
        {"key": k, "dataType": "number", "unit": None} for k in keys
    ]
    device = await make_device(zone, await make_device_type(tenant, channels=channels))
    viewer = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    headers = auth_headers(viewer, tenant)
    await owner_conn.execute(
        text('alter table channels alter column key type text collate "en-US-x-icu"')
    )
    try:
        icu = (
            (
                await owner_conn.execute(
                    text("select key from channels where device_id = :d order by key"),
                    {"d": device.id},
                )
            )
            .scalars()
            .all()
        )
        assert icu != sorted(keys), "the ICU collation should order these keys differently"
        latest = await client.get(f"{DEVICES}/{device.id}/telemetry/latest", headers=headers)
        assert [x["key"] for x in latest.json()["readings"]] == sorted(keys)
        bulk = await client.get(f"{BULK}?deviceId={device.id}", headers=headers)
        assert [x["key"] for x in bulk.json()["items"][0]["readings"]] == sorted(keys)
    finally:
        await owner_conn.execute(
            text('alter table channels alter column key type text collate "default"')
        )


@pytest.mark.parametrize("name", ["from", "to"])
@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
async def test_history_extreme_range_bounds_are_400(
    client: httpx.AsyncClient, name: str, value: str
) -> None:
    _, device, headers = await _setup()
    other = f"&to={_q(_now())}" if name == "from" else f"&from={_q(_now() - timedelta(hours=1))}"
    url = f"{DEVICES}/{device.id}/telemetry?key=air.temperature&{name}={quote(value, safe='')}"
    r = await client.get(url + other, headers=headers)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_range"
