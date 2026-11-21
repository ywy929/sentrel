"""Events over REST: push scope and bounds, the 422 shapes, reads and their filters."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _ts(**delta: float) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


async def _setup(
    slug: str = "acme", scopes: tuple[str, ...] = ("events:write", "telemetry:read")
) -> tuple[Tenant, Site, Device, dict[str, str]]:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    device = await make_device(await make_zone(site), await make_device_type(tenant))
    _, key = await make_service_key(tenant, scopes=scopes, name=f"key-{slug}")
    return tenant, site, device, _bearer(key)


def _url(device: Device) -> str:
    return f"{API}/devices/{device.id}/events"


def _event(type_: str = "door", ts: str | None = None, **body: Any) -> dict[str, Any]:
    return {"type": type_, "ts": ts or _ts(minutes=1), "body": body}


async def test_push_returns_counts_and_redelivery_is_ignored(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, site, device, headers = await _setup()
    batch = {"events": [_event(n=1), _event(n=2)]}
    r = await client.post(_url(device), json=batch, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"inserted": 2, "ignored": 0, "dropped": 0}
    r = await client.post(_url(device), json=batch, headers=headers)
    assert r.json() == {"inserted": 0, "ignored": 2, "dropped": 0}
    row = (await owner_conn.execute(text("select site_id, source from events limit 1"))).one()
    assert (row[0], row[1]) == (site.id, "rest")


async def test_push_requires_events_write_people_403(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant, _, device, _ = await _setup()
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    body = {"events": [_event()]}
    r = await client.post(_url(device), json=body, headers=auth_headers(admin, tenant))
    assert r.status_code == 403
    _, other = await make_service_key(tenant, scopes=("telemetry:read",), name="reader")
    r = await client.post(_url(device), json=body, headers=_bearer(other))
    assert r.status_code == 403
    r = await client.post(_url(device), json=body)
    assert r.status_code == 401
    assert (await owner_conn.execute(text("select count(*) from events"))).scalar_one() == 0


async def test_batch_bounds_and_naive_ts_422(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, _, device, headers = await _setup()
    cases: list[dict[str, Any]] = [
        {"events": []},
        {"events": [_event(n=i) for i in range(101)]},
        {"events": [_event(ts="2026-11-21T12:00:00")]},
        {"events": [_event(type_="Bad Type")]},
        {"events": [_event(type_="1door")]},
        {"events": [{"type": "door", "ts": _ts(), "body": [1]}]},
        {"events": [_event(blob="x" * 17000)]},
        {"events": [_event(blob="a\u0000b")]},
    ]
    for body in cases:
        r = await client.post(_url(device), json=body, headers=headers)
        assert r.status_code == 422, (body, r.text)
        assert r.json()["error"]["code"] == "validation_error"
    ok = await client.post(
        _url(device), json={"events": [_event(n=i) for i in range(100)]}, headers=headers
    )
    assert ok.json() == {"inserted": 100, "ignored": 0, "dropped": 0}


async def test_oversize_body_error_path_names_the_event(client: httpx.AsyncClient) -> None:
    _, _, device, headers = await _setup()
    body = {"events": [_event(n=1), _event(blob="x" * 17000)]}
    r = await client.post(_url(device), json=body, headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["details"]["errors"][0]["loc"] == ["body", "events.1.body"]


async def test_snapshot_invalid_is_422_with_path_and_writes_nothing(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant, _, device, headers = await _setup()
    other_tenant, _, other_device, _ = await _setup("borealis")
    foreign = f"t/{other_tenant.id}/d/{other_device.id}/2026/11/21/a.jpg"
    own = f"t/{tenant.id}/d/{device.id}/2026/11/21/a.jpg"
    body = {"events": [_event(), _event("snapshot", key=own), _event("snapshot", key=foreign)]}
    r = await client.post(_url(device), json=body, headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["details"]["errors"][0]["loc"] == ["body", "events.2.body.key"]
    assert foreign not in r.text
    assert (await owner_conn.execute(text("select count(*) from events"))).scalar_one() == 0
    ok = await client.post(
        _url(device), json={"events": [_event("snapshot", key=own, extra=1)]}, headers=headers
    )
    assert ok.json()["inserted"] == 1


async def test_future_event_is_dropped_not_rejected(client: httpx.AsyncClient) -> None:
    _, _, device, headers = await _setup()
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    r = await client.post(
        _url(device), json={"events": [_event(ts=future), _event()]}, headers=headers
    )
    assert r.json() == {"inserted": 1, "ignored": 0, "dropped": 1}


async def test_cross_tenant_push_and_read_404(client: httpx.AsyncClient) -> None:
    _, _, device_a, headers_a = await _setup("acme")
    _, site_b, device_b, headers_b = await _setup("borealis")
    r = await client.post(_url(device_a), json={"events": [_event()]}, headers=headers_a)
    event_id = (await client.get(f"{API}/events", headers=headers_a)).json()["items"][0]["id"]
    assert r.status_code == 200
    r = await client.post(_url(device_a), json={"events": [_event()]}, headers=headers_b)
    assert r.status_code == 404
    assert (await client.get(f"{API}/events/{event_id}", headers=headers_b)).status_code == 404
    assert (await client.get(f"{API}/events/{event_id}", headers=headers_a)).status_code == 200
    r = await client.get(f"{API}/events", params={"deviceId": str(device_a.id)}, headers=headers_b)
    assert r.status_code == 404
    r = await client.get(f"{API}/events", headers=headers_b)
    assert r.json()["items"] == []
    assert device_b.id != device_a.id and site_b.id


async def test_events_list_filters_and_unknown_filter_404(client: httpx.AsyncClient) -> None:
    tenant, site, device, headers = await _setup()
    zone2 = await make_zone(await make_site(tenant, "Depot"), "Dock")
    device2 = await make_device(zone2, await make_device_type(tenant, name="Other"), "dev-2")
    base = datetime.now(UTC) - timedelta(hours=1)

    def at(minutes: int) -> str:
        return (base + timedelta(minutes=minutes)).isoformat()

    r = await client.post(
        _url(device),
        json={"events": [_event("door", at(0), n=1), _event("alarm", at(10), n=2)]},
        headers=headers,
    )
    assert r.status_code == 200
    r = await client.post(
        _url(device2), json={"events": [_event("door", at(20), n=3)]}, headers=headers
    )
    assert r.status_code == 200

    async def ids(**params: Any) -> list[int]:
        r = await client.get(f"{API}/events", params=params, headers=headers)
        assert r.status_code == 200, r.text
        return sorted(e["body"]["n"] for e in r.json()["items"])

    assert await ids() == [1, 2, 3]
    assert await ids(deviceId=str(device.id)) == [1, 2]
    assert await ids(siteId=str(site.id)) == [1, 2]
    assert await ids(type="door") == [1, 3]
    assert await ids(**{"from": at(10)}) == [2, 3]  # inclusive
    assert await ids(to=at(10)) == [1]  # exclusive
    assert await ids(deviceId=str(device.id), type="door", **{"from": at(0), "to": at(20)}) == [1]

    for params in ({"deviceId": str(uuid.uuid4())}, {"siteId": str(uuid.uuid4())}):
        r = await client.get(f"{API}/events", params=params, headers=headers)
        assert r.status_code == 404, params
        assert r.json()["error"]["code"] == "not_found"
    r = await client.get(f"{API}/events", params={"type": "Bad Type"}, headers=headers)
    assert r.status_code == 422


async def test_events_list_orders_by_ts_across_batches_and_pages(
    client: httpx.AsyncClient,
) -> None:
    _, _, device, headers = await _setup()
    base = datetime.now(UTC) - timedelta(hours=2)

    def at(minutes: int) -> str:
        return (base + timedelta(minutes=minutes)).isoformat()

    # One batch out of order, a later batch (a backfill) carrying older and newer instants.
    for batch in ([5, 1, 9, 3], [0, 7, 7, 2]):
        events = [_event(ts=at(m), m=m, i=i) for i, m in enumerate(batch)]
        r = await client.post(_url(device), json={"events": events}, headers=headers)
        assert r.status_code == 200
    expected = [9, 7, 7, 5, 3, 2, 1, 0]
    for limit in (3, 50):
        seen: list[int] = []
        ids: list[str] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor
            page = (await client.get(f"{API}/events", params=params, headers=headers)).json()
            seen += [e["body"]["m"] for e in page["items"]]
            ids += [e["id"] for e in page["items"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert seen == expected
        assert len(set(ids)) == 8
    bad = await client.get(f"{API}/events", params={"cursor": "bm9wZQ=="}, headers=headers)
    assert bad.status_code == 400


async def test_out_of_range_ts_is_422(client: httpx.AsyncClient) -> None:
    _, _, device, headers = await _setup()
    extreme = "0001-01-01T00:00:00+14:00"
    r = await client.post(
        _url(device), json={"events": [_event(), _event(ts=extreme)]}, headers=headers
    )
    assert r.status_code == 422
    assert r.json()["error"]["details"]["errors"][0]["loc"] == ["body", "events.1.ts"]


async def test_read_needs_telemetry_read(client: httpx.AsyncClient) -> None:
    tenant, _, _, _ = await _setup()
    _, key = await make_service_key(tenant, scopes=("events:write",), name="writer-only")
    assert (await client.get(f"{API}/events", headers=_bearer(key))).status_code == 403
    viewer = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    r = await client.get(f"{API}/events", headers=auth_headers(viewer, tenant))
    assert r.status_code == 200
