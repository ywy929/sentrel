import asyncio
import uuid
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.db.session import tenant_session
from sentrel.devices.routes_devices import load_device
from sentrel.devices.routes_gateways import load_gateway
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

DEVICES = "/api/v1/devices"
GATEWAYS = "/api/v1/gateways"
ZONES = "/api/v1/zones"
SITES = "/api/v1/sites"
TYPES = "/api/v1/device-types"
TIMEOUT = 10  # seconds; a safety net only, never the synchronisation mechanism

SORTED_DEFAULT_CHANNELS = [
    {"key": "air.humidity", "dataType": "number", "unit": "%"},
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "door.open", "dataType": "boolean", "unit": None},
]


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


def _body(zone: Any, device_type: Any, **overrides: Any) -> dict[str, Any]:
    return {
        "zoneId": str(zone.id),
        "deviceTypeId": str(device_type.id),
        "externalId": "dev-1",
        "name": "Device 1",
        **overrides,
    }


async def _count(conn: AsyncConnection, sql: str, **params: Any) -> int:
    return int((await conn.execute(text(sql), params)).scalar_one())


async def test_create_with_gateway_creates_channels_from_type(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    gateway = await make_gateway(site)
    h = await _headers(acme)
    created = await client.post(
        DEVICES,
        json=_body(zone, device_type, gatewayId=str(gateway.id), name="  Cold room 1  "),
        headers=h,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["zoneId"] == str(zone.id)
    assert body["gatewayId"] == str(gateway.id)
    assert body["deviceTypeId"] == str(device_type.id)
    assert body["externalId"] == "dev-1"
    assert body["name"] == "Cold room 1"
    assert body["channels"] == SORTED_DEFAULT_CHANNELS
    assert {"id", "createdAt", "updatedAt"} <= body.keys()

    got = await client.get(f"{DEVICES}/{body['id']}", headers=h)
    assert got.status_code == 200
    assert got.json() == body


async def test_create_without_gateway_makes_a_self_reporting_gateway_in_the_zone_site(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    h = await _headers(acme)
    created = await client.post(DEVICES, json=_body(zone, device_type), headers=h)
    assert created.status_code == 201, created.text
    gateway = (await client.get(f"{GATEWAYS}/{created.json()['gatewayId']}", headers=h)).json()
    assert gateway["kind"] == "self_reporting"
    assert gateway["transport"] == "broker"
    assert gateway["name"] == "Device 1"
    assert gateway["siteId"] == str(site.id)
    assert created.json()["channels"] == SORTED_DEFAULT_CHANNELS


async def test_gateway_in_another_site_is_400_site_mismatch(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    other_site = await make_site(acme, "depot-south")
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    gateway = await make_gateway(other_site)
    h = await _headers(acme)
    r = await client.post(
        DEVICES, json=_body(zone, device_type, gatewayId=str(gateway.id)), headers=h
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "site_mismatch"


async def test_self_reporting_gateway_cannot_be_shared_400(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    h = await _headers(acme)
    first = (await client.post(DEVICES, json=_body(zone, device_type), headers=h)).json()
    r = await client.post(
        DEVICES,
        json=_body(zone, device_type, externalId="dev-2", gatewayId=first["gatewayId"]),
        headers=h,
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "gateway_not_shared"


async def test_other_tenants_zone_type_or_gateway_is_404_and_nothing_created(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    gateway = await make_gateway(site)
    borealis = await make_tenant("borealis")
    site_b = await make_site(borealis)
    zone_b = await make_zone(site_b)
    type_b = await make_device_type(borealis)
    gateway_b = await make_gateway(site_b)
    h = await _headers(acme)
    for body in (
        _body(zone_b, device_type, gatewayId=str(gateway.id)),
        _body(zone_b, device_type),
        _body(zone, type_b, gatewayId=str(gateway.id)),
        _body(zone, type_b),
        _body(zone, device_type, gatewayId=str(gateway_b.id)),
        _body(zone, device_type, gatewayId=str(uuid.uuid4())),
        _body(zone, device_type, zoneId=str(uuid.uuid4())),
        _body(zone, device_type, deviceTypeId=str(uuid.uuid4())),
    ):
        r = await client.post(DEVICES, json=body, headers=h)
        assert r.status_code == 404, body
        assert r.json()["error"]["code"] == "not_found"
        for needle in (str(zone_b.id), str(type_b.id), str(gateway_b.id), "borealis"):
            assert needle not in r.text
    assert await _count(owner_conn, "select count(*) from devices") == 0
    assert await _count(owner_conn, "select count(*) from channels") == 0
    assert await _count(owner_conn, "select count(*) from gateways") == 2  # the two factory ones


async def test_duplicate_external_id_is_409_and_reusable_after_delete(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    h = await _headers(acme)
    first = await client.post(DEVICES, json=_body(zone, device_type), headers=h)
    assert first.status_code == 201
    again = await client.post(DEVICES, json=_body(zone, device_type, name="Other"), headers=h)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "external_id_taken"
    upper = await client.post(DEVICES, json=_body(zone, device_type, externalId="DEV-1"), headers=h)
    assert upper.status_code == 201  # external ids are case-sensitive
    assert (await client.delete(f"{DEVICES}/{first.json()['id']}", headers=h)).status_code == 204
    reused = await client.post(DEVICES, json=_body(zone, device_type), headers=h)
    assert reused.status_code == 201


async def test_same_external_id_allowed_in_two_tenants(client: httpx.AsyncClient) -> None:
    for slug in ("acme", "borealis"):
        tenant = await make_tenant(slug)
        zone = await make_zone(await make_site(tenant))
        device_type = await make_device_type(tenant)
        r = await client.post(
            DEVICES, json=_body(zone, device_type), headers=await _headers(tenant)
        )
        assert r.status_code == 201


async def test_invalid_external_ids_are_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device_type = await make_device_type(acme)
    h = await _headers(acme)
    for external_id in ("", " x", "x ", "a b", "-ab", ".ab", "a/b", "a" * 101, "é1"):
        r = await client.post(
            DEVICES, json=_body(zone, device_type, externalId=external_id), headers=h
        )
        assert r.status_code == 422, external_id
        assert r.json()["error"]["code"] == "validation_error"
    for i, external_id in enumerate(("A" + "b" * 99, "eui:00-11.22_ab", "7")):
        r = await client.post(
            DEVICES,
            json=_body(zone, device_type, externalId=external_id, name=f"D{i}"),
            headers=h,
        )
        assert r.status_code == 201, external_id


async def test_patch_moves_zone_within_site_and_rejects_other_site(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site, "Freezer 1")
    zone_2 = await make_zone(site, "Freezer 2")
    other_zone = await make_zone(await make_site(acme, "depot-south"), "Freezer 9")
    zone_b = await make_zone(await make_site(await make_tenant("borealis")))
    device_type = await make_device_type(acme)
    h = await _headers(acme)
    device = (await client.post(DEVICES, json=_body(zone, device_type), headers=h)).json()
    url = f"{DEVICES}/{device['id']}"

    moved = await client.patch(url, json={"zoneId": str(zone_2.id), "name": "Moved"}, headers=h)
    assert moved.status_code == 200, moved.text
    assert moved.json()["zoneId"] == str(zone_2.id)
    assert moved.json()["name"] == "Moved"
    assert moved.json()["channels"] == SORTED_DEFAULT_CHANNELS

    r = await client.patch(url, json={"zoneId": str(other_zone.id)}, headers=h)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "site_mismatch"
    for zone_id in (zone_b.id, uuid.uuid4()):
        r = await client.patch(url, json={"zoneId": str(zone_id)}, headers=h)
        assert r.status_code == 404
    assert (await client.get(url, headers=h)).json()["zoneId"] == str(zone_2.id)

    for bad in ({}, {"name": None}, {"zoneId": None}, {"name": " "}):
        assert (await client.patch(url, json=bad, headers=h)).status_code == 422, bad


async def test_type_gateway_external_id_immutable_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    other_type = await make_device_type(acme, "Other")
    gateway = await make_gateway(site)
    h = await _headers(acme)
    device = (await client.post(DEVICES, json=_body(zone, device_type), headers=h)).json()
    url = f"{DEVICES}/{device['id']}"
    for bad in (
        {"deviceTypeId": str(other_type.id)},
        {"gatewayId": str(gateway.id)},
        {"externalId": "dev-9"},
    ):
        r = await client.patch(url, json=bad, headers=h)
        assert r.status_code == 422, bad
        assert r.json()["error"]["code"] == "validation_error"
    assert (await client.get(url, headers=h)).json() == device


async def test_list_filters(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone_1 = await make_zone(site, "Freezer 1")
    zone_2 = await make_zone(site, "Freezer 2")
    type_1 = await make_device_type(acme, "Type 1")
    type_2 = await make_device_type(acme, "Type 2")
    gateway = await make_gateway(site)
    a = await make_device(zone_1, type_1, "a", "A", gateway=gateway)
    b = await make_device(zone_1, type_2, "b", "B")
    c = await make_device(zone_2, type_1, "c", "C", gateway=gateway)
    deleted = await make_device(zone_2, type_2, "d", "D", gateway=gateway)
    h = await _headers(acme)
    assert (await client.delete(f"{DEVICES}/{deleted.id}", headers=h)).status_code == 204
    other = await make_tenant("borealis")
    await make_device(
        await make_zone(await make_site(other)), await make_device_type(other), "a", "Theirs"
    )

    async def names(**params: str) -> list[str]:
        r = await client.get(DEVICES, params=params, headers=h)
        assert r.status_code == 200, r.text
        return sorted(i["name"] for i in r.json()["items"])

    assert await names() == ["A", "B", "C"]
    assert await names(zoneId=str(zone_1.id)) == ["A", "B"]
    assert await names(gatewayId=str(gateway.id)) == ["A", "C"]
    assert await names(deviceTypeId=str(type_1.id)) == ["A", "C"]
    assert await names(zoneId=str(zone_1.id), deviceTypeId=str(type_2.id)) == ["B"]
    assert await names(zoneId=str(uuid.uuid4())) == []
    assert (await client.get(DEVICES, params={"zoneId": "nope"}, headers=h)).status_code == 422
    items = (await client.get(DEVICES, headers=h)).json()["items"]
    assert all(i["channels"] == SORTED_DEFAULT_CHANNELS for i in items)
    assert {i["id"] for i in items} == {str(a.id), str(b.id), str(c.id)}


async def test_delete_device_deletes_its_self_reporting_gateway(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    physical = await make_gateway(site)
    own = await make_device(zone, device_type, "own", "Own")
    shared = await make_device(zone, device_type, "shared", "Shared", gateway=physical)
    h = await _headers(acme)
    assert (await client.delete(f"{DEVICES}/{own.id}", headers=h)).status_code == 204
    assert (await client.get(f"{DEVICES}/{own.id}", headers=h)).status_code == 404
    assert (await client.get(f"{GATEWAYS}/{own.gateway_id}", headers=h)).status_code == 404
    assert (await client.delete(f"{DEVICES}/{own.id}", headers=h)).status_code == 404

    assert (await client.delete(f"{DEVICES}/{shared.id}", headers=h)).status_code == 204
    assert (await client.get(f"{GATEWAYS}/{physical.id}", headers=h)).status_code == 200


async def test_zone_delete_cascades_devices(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site, "Freezer 1")
    other_zone = await make_zone(site, "Freezer 2")
    device_type = await make_device_type(acme)
    physical = await make_gateway(site)
    own = await make_device(zone, device_type, "own", "Own")
    shared = await make_device(zone, device_type, "shared", "Shared", gateway=physical)
    survivor = await make_device(other_zone, device_type, "survivor", "Survivor")
    h = await _headers(acme)
    assert (await client.delete(f"{ZONES}/{zone.id}", headers=h)).status_code == 204
    for device in (own, shared):
        assert (await client.get(f"{DEVICES}/{device.id}", headers=h)).status_code == 404
    assert (await client.get(f"{GATEWAYS}/{own.gateway_id}", headers=h)).status_code == 404
    assert (await client.get(f"{GATEWAYS}/{physical.id}", headers=h)).status_code == 200
    assert (await client.get(f"{DEVICES}/{survivor.id}", headers=h)).status_code == 200
    assert (await client.get(f"{GATEWAYS}/{survivor.gateway_id}", headers=h)).status_code == 200
    stamps = (
        await owner_conn.execute(
            text(
                "select d.deleted_at, g.deleted_at from devices d "
                "join gateways g on g.id = d.gateway_id where d.id = :id"
            ),
            {"id": own.id},
        )
    ).one()
    assert stamps[0] is not None and stamps[0] == stamps[1]


async def test_site_delete_cascades_devices_and_gateways(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    physical = await make_gateway(site)
    own = await make_device(zone, device_type, "own", "Own")
    shared = await make_device(zone, device_type, "shared", "Shared", gateway=physical)
    h = await _headers(acme)
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 204
    for device in (own, shared):
        assert (await client.get(f"{DEVICES}/{device.id}", headers=h)).status_code == 404
    assert (await client.get(DEVICES, headers=h)).json()["items"] == []
    live = await _count(
        owner_conn,
        "select count(*) from devices where tenant_id = :t and deleted_at is null",
        t=acme.id,
    )
    assert live == 0
    live_gateways = await _count(
        owner_conn,
        "select count(*) from gateways where tenant_id = :t and deleted_at is null",
        t=acme.id,
    )
    assert live_gateways == 0
    # The external id is free again.
    zone_2 = await make_zone(await make_site(acme, "depot-south"))
    r = await client.post(DEVICES, json=_body(zone_2, device_type, externalId="own"), headers=h)
    assert r.status_code == 201


async def test_gateway_with_live_devices_is_409_gateway_in_use(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    physical = await make_gateway(site)
    shared = await make_device(zone, device_type, "shared", "Shared", gateway=physical)
    own = await make_device(zone, device_type, "own", "Own")
    h = await _headers(acme)
    for gateway_id in (physical.id, own.gateway_id):
        r = await client.delete(f"{GATEWAYS}/{gateway_id}", headers=h)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "gateway_in_use"
        assert (await client.get(f"{GATEWAYS}/{gateway_id}", headers=h)).status_code == 200
    assert (await client.delete(f"{DEVICES}/{shared.id}", headers=h)).status_code == 204
    assert (await client.delete(f"{GATEWAYS}/{physical.id}", headers=h)).status_code == 204


async def test_type_with_live_devices_is_409_type_in_use(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device_type = await make_device_type(acme)
    device = await make_device(zone, device_type)
    h = await _headers(acme)
    r = await client.delete(f"{TYPES}/{device_type.id}", headers=h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "type_in_use"
    assert (await client.get(f"{TYPES}/{device_type.id}", headers=h)).status_code == 200
    assert (await client.delete(f"{DEVICES}/{device.id}", headers=h)).status_code == 204
    assert (await client.delete(f"{TYPES}/{device_type.id}", headers=h)).status_code == 204


async def test_other_tenants_device_is_404_on_get_patch_delete_and_unchanged(
    client_b: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device = await make_device(zone, await make_device_type(acme), name="Device 1")
    url = f"{DEVICES}/{device.id}"
    for r in (
        await client_b.get(url),
        await client_b.patch(url, json={"name": "Hijacked"}),
        await client_b.delete(url),
    ):
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
    listed = await client_b.get(DEVICES, params={"zoneId": str(zone.id)})
    assert listed.json()["items"] == []
    row = (
        await owner_conn.execute(
            text("select name, deleted_at from devices where id = :id"), {"id": device.id}
        )
    ).one()
    assert row.name == "Device 1"
    assert row.deleted_at is None


async def test_viewer_can_read_but_not_write(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device_type = await make_device_type(acme)
    device = await make_device(zone, device_type)
    h = await _headers(acme, "viewer")
    assert (await client.get(f"{DEVICES}/{device.id}", headers=h)).status_code == 200
    assert (await client.get(DEVICES, headers=h)).status_code == 200
    r = await client.post(DEVICES, json=_body(zone, device_type, externalId="x"), headers=h)
    assert r.status_code == 403
    r = await client.patch(f"{DEVICES}/{device.id}", json={"name": "N"}, headers=h)
    assert r.status_code == 403
    assert (await client.delete(f"{DEVICES}/{device.id}", headers=h)).status_code == 403


async def test_database_refuses_device_with_another_tenants_gateway(
    owner_conn: AsyncConnection,
) -> None:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device_type = await make_device_type(acme)
    borealis = await make_tenant("borealis")
    gateway_b = await make_gateway(await make_site(borealis))
    with pytest.raises(IntegrityError) as caught:
        await owner_conn.execute(
            text(
                "insert into devices "
                "(id, tenant_id, zone_id, gateway_id, device_type_id, external_id, name) "
                "values (gen_random_uuid(), :tenant, :zone, :gateway, :type, 'x', 'X')"
            ),
            {"tenant": acme.id, "zone": zone.id, "gateway": gateway_b.id, "type": device_type.id},
        )
    assert isinstance(caught.value.orig.__cause__, asyncpg.exceptions.ForeignKeyViolationError)  # type: ignore[union-attr]


async def test_database_requires_a_gateway_and_a_type(owner_conn: AsyncConnection) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    gateway = await make_gateway(site)
    for gateway_id, type_id in ((None, device_type.id), (gateway.id, None)):
        with pytest.raises(IntegrityError) as caught:
            await owner_conn.execute(
                text(
                    "insert into devices "
                    "(id, tenant_id, zone_id, gateway_id, device_type_id, external_id, name) "
                    "values (gen_random_uuid(), :tenant, :zone, :gateway, :type, 'x', 'X')"
                ),
                {"tenant": acme.id, "zone": zone.id, "gateway": gateway_id, "type": type_id},
            )
        assert isinstance(
            caught.value.orig.__cause__,  # type: ignore[union-attr]
            asyncpg.exceptions.NotNullViolationError,
        )


async def test_zone_move_during_site_delete_never_deadlocks(
    client: httpx.AsyncClient, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    """A transaction deletes the site the way site delete does: zones first, then devices.
    A PATCH moving a device to another zone of that site must not hold the device while it
    waits for the zone, or the two deadlock and Postgres aborts one (a 500). It must wait,
    then find the zone gone: 404."""
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site, "Freezer 1")
    zone_2 = await make_zone(site, "Freezer 2")
    device = await make_device(zone, await make_device_type(acme))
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
            await holder.execute(
                text("update zones set deleted_at = now() where site_id = :id"), {"id": site.id}
            )
            request = asyncio.create_task(
                client.patch(f"{DEVICES}/{device.id}", json={"zoneId": str(zone_2.id)}, headers=h)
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
                    assert not request.done(), "the PATCH did not wait for the zone lock"
                    await asyncio.sleep(0.01)
            # Site delete's next step: the devices of its zones. With the PATCH holding the
            # device, this would wait on it while the PATCH waits on the zone.
            await asyncio.wait_for(
                holder.execute(
                    text(
                        "update devices set deleted_at = now() where zone_id in "
                        "(select id from zones where site_id = :id) and deleted_at is null"
                    ),
                    {"id": site.id},
                ),
                timeout=TIMEOUT,
            )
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
    row = (
        await owner_conn.execute(
            text("select zone_id, deleted_at from devices where id = :id"), {"id": device.id}
        )
    ).one()
    assert row.zone_id == zone.id
    assert row.deleted_at is not None


async def _wait_until_blocked_by(
    owner_conn: AsyncConnection, holder_pid: int, request: "asyncio.Task[httpx.Response]"
) -> None:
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
                return
            assert not request.done(), "the request did not wait for the site lock"
            await asyncio.sleep(0.01)


async def _delete_site_like_site_delete(holder: AsyncConnection, site_id: uuid.UUID) -> None:
    """Site delete's steps after its site FOR UPDATE: zones, devices, gateways, the site."""
    for sql in (
        "update zones set deleted_at = now() where site_id = :id and deleted_at is null",
        "update devices set deleted_at = now() where zone_id in "
        "(select id from zones where site_id = :id) and deleted_at is null",
        "update gateways set deleted_at = now() where site_id = :id and deleted_at is null",
        "update sites set deleted_at = now() where id = :id",
    ):
        await asyncio.wait_for(holder.execute(text(sql), {"id": site_id}), timeout=TIMEOUT)


async def test_device_create_without_gateway_during_site_delete_never_deadlocks(
    client: httpx.AsyncClient, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    """Site delete holds the site FOR UPDATE, then updates its zones. A device create without
    a gateway inserts a self_reporting gateway, whose foreign key to the site takes a key share
    lock on it. If the create held the zone while waiting for the site, the two would deadlock
    (a 500). It must lock the site first, wait, then find it gone: 404, nothing created."""
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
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
                client.post(DEVICES, json=_body(zone, device_type), headers=h)
            )
            await _wait_until_blocked_by(owner_conn, holder_pid, request)
            await _delete_site_like_site_delete(holder, site.id)
        response = await asyncio.wait_for(request, timeout=TIMEOUT)
    finally:
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await holder.close()
    assert response.status_code == 404, response.text
    assert await _count(owner_conn, "select count(*) from devices where deleted_at is null") == 0
    assert await _count(owner_conn, "select count(*) from gateways where deleted_at is null") == 0


async def test_device_create_with_gateway_during_site_delete_is_404(
    client: httpx.AsyncClient, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    """The same race on the path with a gatewayId: the site is locked first there too."""
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(acme)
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
                    DEVICES,
                    json=_body(zone, device_type, gatewayId=str(gateway.id)),
                    headers=h,
                )
            )
            await _wait_until_blocked_by(owner_conn, holder_pid, request)
            await _delete_site_like_site_delete(holder, site.id)
        response = await asyncio.wait_for(request, timeout=TIMEOUT)
    finally:
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await holder.close()
    assert response.status_code == 404, response.text
    assert await _count(owner_conn, "select count(*) from devices where deleted_at is null") == 0


async def test_renaming_a_device_renames_its_self_reporting_gateway_only(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    shared = await make_gateway(site, "Dock gateway")
    h = await _headers(acme)
    own = (await client.post(DEVICES, json=_body(zone, device_type), headers=h)).json()
    on_shared = (
        await client.post(
            DEVICES,
            json=_body(zone, device_type, externalId="dev-2", gatewayId=str(shared.id)),
            headers=h,
        )
    ).json()

    r = await client.patch(f"{DEVICES}/{own['id']}", json={"name": "Renamed"}, headers=h)
    assert r.status_code == 200, r.text
    r = await client.patch(f"{DEVICES}/{on_shared['id']}", json={"name": "Other"}, headers=h)
    assert r.status_code == 200, r.text

    gateway = (await client.get(f"{GATEWAYS}/{own['gatewayId']}", headers=h)).json()
    assert gateway["name"] == "Renamed"
    assert (await client.get(f"{GATEWAYS}/{shared.id}", headers=h)).json()["name"] == "Dock gateway"


async def test_device_in_service_defaults_true_and_patches(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device = await make_device(zone, await make_device_type(acme))
    h = await _headers(acme)
    assert (await client.get(f"{DEVICES}/{device.id}", headers=h)).json()["inService"] is True
    r = await client.patch(f"{DEVICES}/{device.id}", json={"inService": False}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["inService"] is False
    assert (await client.get(f"{DEVICES}/{device.id}", headers=h)).json()["inService"] is False
    r = await client.patch(f"{DEVICES}/{device.id}", json={"inService": None}, headers=h)
    assert r.status_code == 422
    r = await client.patch(f"{DEVICES}/{device.id}", json={"inService": True}, headers=h)
    assert r.json()["inService"] is True
    listed = (await client.get(DEVICES, headers=h)).json()["items"]
    assert listed[0]["inService"] is True


async def test_device_update_lock_is_no_key_update(owner_engine: AsyncEngine) -> None:
    """A device or gateway row locked for update does not block an insert that takes
    FOR KEY SHARE on it through a composite foreign key (a channel, a device)."""
    acme = await make_tenant("acme")
    site = await make_site(acme)
    zone = await make_zone(site)
    device_type = await make_device_type(acme)
    device = await make_device(zone, device_type)
    gateway = await make_gateway(site)
    async with tenant_session(acme.id) as db:
        await load_device(db, device.id, lock="update")
        await load_gateway(db, gateway.id, lock="update")
        async with owner_engine.connect() as other:
            await other.execute(text("select set_config('app.scope', 'system', false)"))
            await asyncio.wait_for(
                other.execute(
                    text(
                        "insert into channels (id, tenant_id, device_id, key, data_type) "
                        "values (gen_random_uuid(), :t, :d, 'extra', 'number')"
                    ),
                    {"t": acme.id, "d": device.id},
                ),
                timeout=2,
            )
            await asyncio.wait_for(
                other.execute(
                    text(
                        "insert into devices (id, tenant_id, zone_id, gateway_id, "
                        "device_type_id, external_id, name) values (gen_random_uuid(), :t, "
                        ":z, :g, :ty, 'other', 'Other')"
                    ),
                    {
                        "t": acme.id,
                        "z": zone.id,
                        "g": gateway.id,
                        "ty": device_type.id,
                    },
                ),
                timeout=2,
            )
            await other.rollback()
