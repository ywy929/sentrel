import uuid
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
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

DEVICES = "/api/v1/devices"
GATEWAYS = "/api/v1/gateways"
ZONES = "/api/v1/zones"
SITES = "/api/v1/sites"
TYPES = "/api/v1/device-types"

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
