import asyncio
import uuid

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.tenancy.models import Tenant
from tests.conftest import TEST_BROKER_AUTH_SECRET, auth_headers
from tests.factories import make_gateway, make_integration, make_site, make_tenant, make_user

SITES = "/api/v1/sites"
GATEWAYS = "/api/v1/gateways"
TIMEOUT = 10  # seconds; a safety net only, never the synchronisation mechanism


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
    integration = await make_integration(acme)
    cloud = await client.post(
        url,
        json={"kind": "vendor_cloud", "name": "V", "integrationId": str(integration.id)},
        headers=h,
    )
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
    integration = await make_integration(acme)
    url = f"{SITES}/{site.id}/gateways"
    for kind, transport in (("vendor_cloud", "broker"), ("physical", "vendor_api")):
        r = await client.post(
            url,
            json={
                "kind": kind,
                "name": "X",
                "transport": transport,
                "integrationId": str(integration.id) if kind == "vendor_cloud" else None,
            },
            headers=h,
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


async def test_gateway_create_waits_for_site_delete_then_404(
    client: httpx.AsyncClient, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    """A gateway create reads its site FOR SHARE, so it waits behind a site delete holding the
    site FOR UPDATE, then finds the site gone: 404, no gateway."""
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    holder = await owner_engine.execution_options(isolation_level="READ COMMITTED").connect()
    request: asyncio.Task[httpx.Response] | None = None
    try:
        async with holder.begin():
            await holder.execute(text("select set_config('app.scope', 'system', true)"))
            holder_pid = (await holder.execute(text("select pg_backend_pid()"))).scalar_one()
            await holder.execute(
                text("select id from sites where id = :id for update"), {"id": site.id}
            )
            request = asyncio.create_task(
                client.post(
                    f"{SITES}/{site.id}/gateways",
                    json={"kind": "physical", "name": "Dock"},
                    headers=h,
                )
            )
            async with asyncio.timeout(TIMEOUT):
                while True:
                    blocked = await owner_conn.execute(
                        text(
                            "select exists(select 1 from pg_stat_activity "
                            "where :holder = any(pg_blocking_pids(pid)))"
                        ),
                        {"holder": holder_pid},
                    )
                    if blocked.scalar_one():
                        break
                    assert not request.done(), "the gateway create did not wait for the site"
                    await asyncio.sleep(0.01)
            await holder.execute(
                text("update sites set deleted_at = now() where id = :id"), {"id": site.id}
            )
        response = await asyncio.wait_for(request, timeout=TIMEOUT)
    finally:
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await holder.close()
    assert response.status_code == 404, response.text
    count = await owner_conn.execute(text("select count(*) from gateways"))
    assert count.scalar_one() == 0


async def test_renaming_a_self_reporting_gateway_is_400(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    gateway = await make_gateway(site, "Sensor 1", kind="self_reporting")
    h = await _headers(acme)
    r = await client.patch(f"{GATEWAYS}/{gateway.id}", json={"name": "Renamed"}, headers=h)
    assert r.status_code == 400, r.text
    error = r.json()["error"]
    assert error["code"] == "self_reporting_gateway"
    assert "device" in error["message"]
    assert (await client.get(f"{GATEWAYS}/{gateway.id}", headers=h)).json()["name"] == "Sensor 1"


async def test_issue_credentials_returns_secret_once(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    gateway = await make_gateway(await make_site(acme))
    h = await _headers(acme)
    before = await client.get(f"{GATEWAYS}/{gateway.id}", headers=h)
    assert before.json()["brokerCredentialsIssuedAt"] is None
    issued = await client.post(f"{GATEWAYS}/{gateway.id}/broker-credentials", headers=h)
    assert issued.status_code == 201
    body = issued.json()
    assert body["username"] == str(gateway.id)
    assert body["password"].startswith("gk_") and len(body["password"]) == 46
    assert body["topic"] == f"sentrel/gw/{gateway.id}/up/{{externalId}}"
    shown = await client.get(f"{GATEWAYS}/{gateway.id}", headers=h)
    assert shown.json()["brokerCredentialsIssuedAt"] == body["issuedAt"]
    assert body["password"] not in shown.text
    assert "brokerSecretHash" not in shown.json()


async def test_reissue_invalidates_old_secret(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    gateway = await make_gateway(await make_site(acme))
    h = await _headers(acme)
    first = (await client.post(f"{GATEWAYS}/{gateway.id}/broker-credentials", headers=h)).json()
    second = (await client.post(f"{GATEWAYS}/{gateway.id}/broker-credentials", headers=h)).json()
    assert first["password"] != second["password"]
    broker = {"Authorization": f"Bearer {TEST_BROKER_AUTH_SECRET}"}

    async def result(password: str) -> str:
        body = {"username": str(gateway.id), "password": password, "clientid": str(gateway.id)}
        response = await client.post("/internal/broker/authenticate", json=body, headers=broker)
        return str(response.json()["result"])

    assert await result(first["password"]) == "deny"
    assert await result(second["password"]) == "allow"


async def test_vendor_cloud_gateway_refused(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    gateway = await make_gateway(await make_site(acme), kind="vendor_cloud")
    response = await client.post(
        f"{GATEWAYS}/{gateway.id}/broker-credentials", headers=await _headers(acme)
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "not_broker_gateway"


async def test_self_reporting_gateway_can_get_credentials(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    gateway = await make_gateway(await make_site(acme), kind="self_reporting")
    response = await client.post(
        f"{GATEWAYS}/{gateway.id}/broker-credentials", headers=await _headers(acme)
    )
    assert response.status_code == 201


async def test_other_tenant_gateway_404(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    gateway = await make_gateway(await make_site(acme))
    other = await make_tenant("borealis")
    response = await client.post(
        f"{GATEWAYS}/{gateway.id}/broker-credentials", headers=await _headers(other)
    )
    assert response.status_code == 404


async def test_issue_requires_hierarchy_write(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    gateway = await make_gateway(await make_site(acme))
    response = await client.post(
        f"{GATEWAYS}/{gateway.id}/broker-credentials",
        headers=await _headers(acme, "viewer"),
    )
    assert response.status_code == 403
