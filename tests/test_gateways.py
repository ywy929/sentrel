import uuid

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_gateway, make_site, make_tenant, make_user

SITES = "/api/v1/sites"
GATEWAYS = "/api/v1/gateways"


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def test_create_get_list_patch_delete(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    created = await client.post(
        f"{SITES}/{site.id}/gateways",
        json={"kind": "physical", "name": "  Dock gateway  ", "hardwareId": "AA:BB"},
        headers=h,
    )
    assert created.status_code == 201
    body = created.json()
    assert body["name"] == "Dock gateway"
    assert body["siteId"] == str(site.id)
    assert body["kind"] == "physical"
    assert body["transport"] == "broker"
    assert body["hardwareId"] == "AA:BB"
    gateway_id = body["id"]

    got = await client.get(f"{GATEWAYS}/{gateway_id}", headers=h)
    assert got.json()["name"] == "Dock gateway"
    listed = (await client.get(f"{SITES}/{site.id}/gateways", headers=h)).json()
    assert [i["id"] for i in listed["items"]] == [gateway_id]

    patched = await client.patch(f"{GATEWAYS}/{gateway_id}", json={"name": "Renamed"}, headers=h)
    assert patched.status_code == 200
    assert patched.json()["name"] == "Renamed"

    assert (await client.delete(f"{GATEWAYS}/{gateway_id}", headers=h)).status_code == 204
    assert (await client.get(f"{GATEWAYS}/{gateway_id}", headers=h)).status_code == 404


async def test_transport_defaults_by_kind(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    url = f"{SITES}/{site.id}/gateways"
    physical = await client.post(url, json={"kind": "physical", "name": "P"}, headers=h)
    cloud = await client.post(url, json={"kind": "vendor_cloud", "name": "V"}, headers=h)
    assert physical.json()["transport"] == "broker"
    assert cloud.json()["transport"] == "vendor_api"
    explicit = await client.post(
        url, json={"kind": "physical", "name": "P2", "transport": "broker"}, headers=h
    )
    assert explicit.status_code == 201


async def test_mismatched_kind_and_transport_is_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    url = f"{SITES}/{site.id}/gateways"
    for kind, transport in (("vendor_cloud", "broker"), ("physical", "vendor_api")):
        r = await client.post(
            url, json={"kind": kind, "name": "X", "transport": transport}, headers=h
        )
        assert r.status_code == 422, (kind, transport)


async def test_self_reporting_cannot_be_created_directly_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    r = await client.post(
        f"{SITES}/{site.id}/gateways", json={"kind": "self_reporting", "name": "X"}, headers=h
    )
    assert r.status_code == 422


async def test_kind_transport_hardware_id_are_immutable_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    gateway = await make_gateway(site, hardware_id="AA:BB")
    h = await _headers(acme)
    url = f"{GATEWAYS}/{gateway.id}"
    for bad in (
        {},
        {"name": None},
        {"kind": "vendor_cloud"},
        {"transport": "vendor_api"},
        {"hardwareId": "CC:DD"},
        {"name": "Ok", "siteId": str(uuid.uuid4())},
    ):
        r = await client.patch(url, json=bad, headers=h)
        assert r.status_code == 422, bad
    got = (await client.get(url, headers=h)).json()
    assert (got["kind"], got["transport"], got["hardwareId"], got["name"]) == (
        "physical",
        "broker",
        "AA:BB",
        "Gateway 1",
    )


async def test_duplicate_hardware_id_is_409_and_reusable_after_delete(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    other_site = await make_site(acme, "depot-south")
    h = await _headers(acme)
    body = {"kind": "physical", "name": "G", "hardwareId": "AA:BB"}
    first = await client.post(f"{SITES}/{site.id}/gateways", json=body, headers=h)
    assert first.status_code == 201
    # Unique per tenant, not per site.
    dup = await client.post(f"{SITES}/{other_site.id}/gateways", json=body, headers=h)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "hardware_id_taken"
    assert (await client.delete(f"{GATEWAYS}/{first.json()['id']}", headers=h)).status_code == 204
    again = await client.post(f"{SITES}/{site.id}/gateways", json=body, headers=h)
    assert again.status_code == 201


async def test_same_hardware_id_allowed_in_two_tenants(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    borealis = await make_tenant("borealis")
    body = {"kind": "physical", "name": "G", "hardwareId": "AA:BB"}
    for tenant in (acme, borealis):
        site = await make_site(tenant)
        r = await client.post(
            f"{SITES}/{site.id}/gateways", json=body, headers=await _headers(tenant)
        )
        assert r.status_code == 201


async def test_gateway_under_other_tenants_or_deleted_site_is_404(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    body = {"kind": "physical", "name": "G"}
    assert (await client_b.post(f"{SITES}/{site.id}/gateways", json=body)).status_code == 404
    assert (await client_b.get(f"{SITES}/{site.id}/gateways")).status_code == 404
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 204
    created = await client.post(f"{SITES}/{site.id}/gateways", json=body, headers=h)
    assert created.status_code == 404
    assert (await client.get(f"{SITES}/{site.id}/gateways", headers=h)).status_code == 404


async def test_list_filters_by_kind(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    await make_gateway(site, "P", kind="physical")
    await make_gateway(site, "V", kind="vendor_cloud")
    h = await _headers(acme)
    url = f"{SITES}/{site.id}/gateways"
    both = (await client.get(url, headers=h)).json()["items"]
    assert sorted(i["name"] for i in both) == ["P", "V"]
    cloud = (await client.get(url, params={"kind": "vendor_cloud"}, headers=h)).json()["items"]
    assert [i["name"] for i in cloud] == ["V"]
    assert (await client.get(url, params={"kind": "bogus"}, headers=h)).status_code == 422


async def test_deleting_site_deletes_its_gateways(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    gateway = await make_gateway(site)
    h = await _headers(acme)
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 204
    assert (await client.get(f"{GATEWAYS}/{gateway.id}", headers=h)).status_code == 404
    deleted = (
        await owner_conn.execute(
            text("select deleted_at from gateways where id = :id"), {"id": gateway.id}
        )
    ).scalar_one()
    assert deleted is not None


async def test_other_tenants_gateway_is_404_on_get_patch_delete_and_unchanged(
    client_b: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    gateway = await make_gateway(site, "Gateway 1")
    url = f"{GATEWAYS}/{gateway.id}"
    for r in (
        await client_b.get(url),
        await client_b.patch(url, json={"name": "Hijacked"}),
        await client_b.delete(url),
    ):
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
    row = (
        await owner_conn.execute(
            text("select name, deleted_at from gateways where id = :id"), {"id": gateway.id}
        )
    ).one()
    assert row.name == "Gateway 1"
    assert row.deleted_at is None


async def test_database_refuses_gateway_under_another_tenants_site(
    owner_conn: AsyncConnection,
) -> None:
    acme = await make_tenant("acme")
    borealis = await make_tenant("borealis")
    site = await make_site(acme)
    with pytest.raises(IntegrityError) as caught:
        await owner_conn.execute(
            text(
                "insert into gateways (id, tenant_id, site_id, kind, transport, name) "
                "values (gen_random_uuid(), :tenant, :site, 'physical', 'broker', 'G')"
            ),
            {"tenant": borealis.id, "site": site.id},
        )
    assert isinstance(caught.value.orig.__cause__, asyncpg.exceptions.ForeignKeyViolationError)  # type: ignore[union-attr]
