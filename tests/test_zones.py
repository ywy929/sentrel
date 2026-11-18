import asyncio
import uuid

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_site, make_tenant, make_user, make_zone

SITES = "/api/v1/sites"
ZONES = "/api/v1/zones"


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def test_create_get_list_patch_delete(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    created = await client.post(
        f"{SITES}/{site.id}/zones", json={"name": "  Freezer 1  ", "description": "-18C"}, headers=h
    )
    assert created.status_code == 201
    body = created.json()
    assert body["name"] == "Freezer 1"
    assert body["siteId"] == str(site.id)
    assert body["description"] == "-18C"
    zone_id = body["id"]

    assert (await client.get(f"{ZONES}/{zone_id}", headers=h)).json()["name"] == "Freezer 1"
    listed = (await client.get(f"{SITES}/{site.id}/zones", headers=h)).json()
    assert [i["id"] for i in listed["items"]] == [zone_id]

    patched = await client.patch(
        f"{ZONES}/{zone_id}", json={"name": "Chiller Room", "description": None}, headers=h
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Chiller Room"
    assert patched.json()["description"] is None

    for bad in ({}, {"siteId": str(uuid.uuid4())}):
        r = await client.patch(f"{ZONES}/{zone_id}", json=bad, headers=h)
        assert r.status_code == 422, bad

    assert (await client.delete(f"{ZONES}/{zone_id}", headers=h)).status_code == 204
    assert (await client.get(f"{ZONES}/{zone_id}", headers=h)).status_code == 404
    assert (await client.get(f"{SITES}/{site.id}/zones", headers=h)).json()["items"] == []
    assert (await client.get(f"{ZONES}/nope", headers=h)).status_code == 422
    assert (await client.get(f"{SITES}/nope/zones", headers=h)).status_code == 422


async def test_zone_under_other_tenants_site_is_404(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    await make_zone(site)
    post = await client_b.post(f"{SITES}/{site.id}/zones", json={"name": "Sneaky"})
    assert post.status_code == 404
    assert (await client_b.get(f"{SITES}/{site.id}/zones")).status_code == 404
    missing = await client.get(f"{SITES}/{uuid.uuid4()}/zones", headers=await _headers(acme))
    assert missing.status_code == 404


async def test_zone_under_deleted_site_is_404(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 204
    posted = await client.post(f"{SITES}/{site.id}/zones", json={"name": "Freezer 1"}, headers=h)
    assert posted.status_code == 404
    assert (await client.get(f"{SITES}/{site.id}/zones", headers=h)).status_code == 404


async def test_duplicate_name_in_site_is_409_case_insensitive(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    url = f"{SITES}/{site.id}/zones"
    assert (await client.post(url, json={"name": "Freezer 1"}, headers=h)).status_code == 201
    dup = await client.post(url, json={"name": "freezer 1"}, headers=h)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "name_taken"
    other = (await client.post(url, json={"name": "Freezer 2"}, headers=h)).json()
    clash = await client.patch(f"{ZONES}/{other['id']}", json={"name": "FREEZER 1"}, headers=h)
    assert clash.status_code == 409
    assert clash.json()["error"]["code"] == "name_taken"


async def test_same_name_allowed_in_different_sites(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    one = await make_site(acme, "depot-north")
    two = await make_site(acme, "depot-south")
    h = await _headers(acme)
    for site in (one, two):
        r = await client.post(f"{SITES}/{site.id}/zones", json={"name": "Freezer 1"}, headers=h)
        assert r.status_code == 201


async def test_blank_or_overlong_name_is_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    h = await _headers(acme)
    for name in ("   ", "", "x" * 81):
        r = await client.post(f"{SITES}/{site.id}/zones", json={"name": name}, headers=h)
        assert r.status_code == 422, name
        assert r.json()["error"]["code"] == "validation_error"
        r = await client.patch(f"{ZONES}/{zone.id}", json={"name": name}, headers=h)
        assert r.status_code == 422, name
    ok = await client.post(f"{SITES}/{site.id}/zones", json={"name": "x" * 80}, headers=h)
    assert ok.status_code == 201


async def test_deleting_site_deletes_its_zones(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    h = await _headers(acme)
    assert (await client.get(f"{ZONES}/{zone.id}", headers=h)).status_code == 200
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 204
    assert (await client.get(f"{ZONES}/{zone.id}", headers=h)).status_code == 404
    deleted = (
        await owner_conn.execute(
            text("select deleted_at from zones where id = :id"), {"id": zone.id}
        )
    ).scalar_one()
    assert deleted is not None


async def test_other_tenants_zone_is_404_on_get_patch_delete_and_unchanged(
    client_b: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site, "Freezer 1")
    url = f"{ZONES}/{zone.id}"
    for r in (
        await client_b.get(url),
        await client_b.patch(url, json={"name": "Hijacked"}),
        await client_b.delete(url),
    ):
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
    row = (
        await owner_conn.execute(
            text("select name, deleted_at from zones where id = :id"), {"id": zone.id}
        )
    ).one()
    assert row.name == "Freezer 1"
    assert row.deleted_at is None


async def test_database_refuses_zone_under_another_tenants_site(
    owner_conn: AsyncConnection,
) -> None:
    acme = await make_tenant("acme")
    borealis = await make_tenant("borealis")
    site = await make_site(acme)
    with pytest.raises(IntegrityError) as caught:
        await owner_conn.execute(
            text(
                "insert into zones (id, tenant_id, site_id, name) "
                "values (gen_random_uuid(), :tenant, :site, 'Freezer 1')"
            ),
            {"tenant": borealis.id, "site": site.id},
        )
    assert isinstance(caught.value.orig.__cause__, asyncpg.exceptions.ForeignKeyViolationError)  # type: ignore[union-attr]


async def test_zone_create_waits_for_concurrent_site_delete_and_then_404s(
    client: httpx.AsyncClient, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    holder = await owner_engine.execution_options(isolation_level="READ COMMITTED").connect()
    try:
        async with holder.begin():
            await holder.execute(text("select set_config('app.scope', 'system', true)"))
            await holder.execute(
                text("select id from sites where id = :id for update"), {"id": site.id}
            )
            request = asyncio.create_task(
                client.post(f"{SITES}/{site.id}/zones", json={"name": "Freezer 1"}, headers=h)
            )
            async with asyncio.timeout(10):
                while True:
                    blocked = await owner_conn.execute(
                        text("select exists(select 1 from pg_locks where not granted)")
                    )
                    if blocked.scalar_one():
                        break
                    assert not request.done(), "the zone POST did not wait for the site lock"
                    await asyncio.sleep(0.01)
            await holder.execute(
                text("update sites set deleted_at = now() where id = :id"), {"id": site.id}
            )
        response = await asyncio.wait_for(request, timeout=10)
    finally:
        await holder.close()
    assert response.status_code == 404
    live = (
        await owner_conn.execute(
            text("select count(*) from zones where site_id = :id and deleted_at is null"),
            {"id": site.id},
        )
    ).scalar_one()
    assert live == 0
