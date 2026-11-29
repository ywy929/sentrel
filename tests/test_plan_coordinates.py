"""Plan coordinates: where things are on a site's plan, in metres."""

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"


async def _admin(tenant: Tenant) -> dict[str, str]:
    user = await make_user(f"admin@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(user, tenant)


async def test_a_site_has_a_plan_size(client: httpx.AsyncClient) -> None:
    h = await _admin(await make_tenant("acme"))
    r = await client.post(
        f"{API}/sites",
        json={
            "slug": "eastgate",
            "name": "Eastgate",
            "timezone": "Europe/London",
            "plan": {"width": 120, "height": 80},
        },
        headers=h,
    )
    assert r.status_code == 201, r.text
    assert r.json()["plan"] == {"width": 120.0, "height": 80.0}
    site_id = r.json()["id"]
    patched = await client.patch(
        f"{API}/sites/{site_id}", json={"plan": {"width": 60.5, "height": 40}}, headers=h
    )
    assert patched.json()["plan"] == {"width": 60.5, "height": 40.0}
    cleared = await client.patch(f"{API}/sites/{site_id}", json={"plan": None}, headers=h)
    assert cleared.json()["plan"] is None


async def test_a_site_without_a_plan_reads_null(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    assert (await client.get(f"{API}/sites/{site.id}", headers=await _admin(acme))).json()[
        "plan"
    ] is None


async def test_a_zone_has_a_plan_rectangle(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _admin(acme)
    site = await make_site(acme)
    r = await client.post(
        f"{API}/sites/{site.id}/zones",
        json={"name": "Blast Freezer", "plan": {"x": 0, "y": 0, "width": 30, "height": 20}},
        headers=h,
    )
    assert r.status_code == 201, r.text
    assert r.json()["plan"] == {"x": 0.0, "y": 0.0, "width": 30.0, "height": 20.0}
    zone_id = r.json()["id"]
    cleared = await client.patch(f"{API}/zones/{zone_id}", json={"plan": None}, headers=h)
    assert cleared.status_code == 200
    assert cleared.json()["plan"] is None


async def test_gateways_and_devices_have_plan_points(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _admin(acme)
    site = await make_site(acme)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    g = await client.patch(
        f"{API}/gateways/{gateway.id}", json={"plan": {"x": 5, "y": 7.25}}, headers=h
    )
    assert g.status_code == 200, g.text
    assert g.json()["plan"] == {"x": 5.0, "y": 7.25}
    device = await make_device(zone, await make_device_type(acme))
    d = await client.patch(
        f"{API}/devices/{device.id}", json={"plan": {"x": 12.5, "y": 3}}, headers=h
    )
    assert d.status_code == 200, d.text
    assert d.json()["plan"] == {"x": 12.5, "y": 3.0}
    listed = (await client.get(f"{API}/devices", params={"zoneId": str(zone.id)}, headers=h)).json()
    assert listed["items"][0]["plan"] == {"x": 12.5, "y": 3.0}
    assert (
        await client.patch(f"{API}/devices/{device.id}", json={"plan": None}, headers=h)
    ).json()["plan"] is None


async def test_out_of_range_values_are_refused(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _admin(acme)
    site = await make_site(acme)
    zone = await make_zone(site)
    device = await make_device(zone, await make_device_type(acme))
    for bad in ({"x": -1, "y": 0}, {"x": 10_001, "y": 0}, {"x": "NaN", "y": 0}, {"x": 1}):
        r = await client.patch(f"{API}/devices/{device.id}", json={"plan": bad}, headers=h)
        assert r.status_code == 422, bad
    for bad_size in ({"width": 0, "height": 10}, {"width": 10, "height": -5}):
        r = await client.patch(f"{API}/sites/{site.id}", json={"plan": bad_size}, headers=h)
        assert r.status_code == 422, bad_size
    flat = await client.patch(
        f"{API}/zones/{zone.id}",
        json={"plan": {"x": 0, "y": 0, "width": 0, "height": 5}},
        headers=h,
    )
    assert flat.status_code == 422


async def test_another_tenant_never_sees_them(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    h = await _admin(acme)
    site = await make_site(acme)
    zone = await make_zone(site)
    device = await make_device(zone, await make_device_type(acme))
    await client.patch(f"{API}/devices/{device.id}", json={"plan": {"x": 1, "y": 2}}, headers=h)
    assert (await client_b.get(f"{API}/devices/{device.id}")).status_code == 404
    assert (
        await client_b.patch(f"{API}/devices/{device.id}", json={"plan": {"x": 9, "y": 9}})
    ).status_code == 404
    assert (await client.get(f"{API}/devices/{device.id}", headers=h)).json()["plan"] == {
        "x": 1.0,
        "y": 2.0,
    }


async def test_a_cleared_plan_is_sql_null(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    h = await _admin(acme)
    zone = await make_zone(await make_site(acme))
    device = await make_device(zone, await make_device_type(acme))
    await client.patch(f"{API}/devices/{device.id}", json={"plan": {"x": 1, "y": 1}}, headers=h)
    await client.patch(f"{API}/devices/{device.id}", json={"plan": None}, headers=h)
    nulls = await owner_conn.execute(
        text("select count(*) from devices where id = :id and plan is null"), {"id": device.id}
    )
    assert nulls.scalar_one() == 1
