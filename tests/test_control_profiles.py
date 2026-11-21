"""Control profiles and zone schedules: step validation, one schedule per zone, the cascades."""

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session
from sentrel.hierarchy.models import Site, Zone
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"
PROFILES = f"{API}/control-profiles"
SCHEDULES = f"{API}/zone-schedules"
COMMANDS: list[dict[str, Any]] = [
    {
        "name": "set_setpoint",
        "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}],
    },
    {"name": "start_defrost"},
]


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def _typed(tenant: Tenant, name: str = "Fridge controller") -> DeviceType:
    device_type = await make_device_type(tenant, name)
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS), "id": device_type.id},
        )
    return device_type


def _step(at: str = "06:00", command: str = "set_setpoint", **params: object) -> dict[str, Any]:
    if command == "set_setpoint" and not params:
        params = {"value": -18}
    return {"at": at, "command": command, "params": params}


def _body(device_type: DeviceType, steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "name": "Night mode",
        "deviceTypeId": str(device_type.id),
        "steps": steps if steps is not None else [_step()],
    }


async def _profile(
    client: httpx.AsyncClient,
    h: dict[str, str],
    device_type: DeviceType,
    name: str = "Night mode",
) -> dict[str, Any]:
    r = await client.post(PROFILES, json={**_body(device_type), "name": name}, headers=h)
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


async def _schedule(
    client: httpx.AsyncClient, h: dict[str, str], zone: Zone, profile: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        SCHEDULES, json={"zoneId": str(zone.id), "profileId": profile["id"]}, headers=h
    )


@pytest.mark.parametrize(
    ("steps", "loc"),
    [
        ([_step("6:00")], ["body", "steps.0.at"]),
        ([_step("24:00")], ["body", "steps.0.at"]),
        ([_step("06:00"), _step("06:00", "start_defrost")], ["body", "steps.1.at"]),
        ([_step(command="reboot")], ["body", "steps.0.command"]),
        ([_step(value=99)], ["body", "steps.0.params.value"]),
        ([_step(value="cold")], ["body", "steps.0.params.value"]),
        ([{"at": "01:00", "command": "set_setpoint"}], ["body", "steps.0.params.value"]),
    ],
)
async def test_profile_steps_validated_against_device_type(
    client: httpx.AsyncClient, steps: list[dict[str, Any]], loc: list[str]
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    r = await client.post(PROFILES, json=_body(await _typed(acme), steps), headers=h)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"]["errors"][0]["loc"] == loc


async def test_profile_step_count_bounds(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    device_type = await _typed(acme)
    for steps in ([], [_step(f"{i // 60:02d}:{i % 60:02d}", "start_defrost") for i in range(49)]):
        r = await client.post(PROFILES, json=_body(device_type, steps), headers=h)
        assert r.status_code == 422, len(steps)
    full = [_step(f"{i:02d}:{j}0", "start_defrost") for i in range(24) for j in range(2)]
    assert len(full) == 48
    r = await client.post(PROFILES, json=_body(device_type, full), headers=h)
    assert r.status_code == 201, r.text


async def test_profile_steps_stored_sorted_and_normalised(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    device_type = await _typed(acme)
    steps = [_step("22:00", value=-20), _step("06:30", "start_defrost"), _step("06:00", value=-18)]
    r = await client.post(PROFILES, json=_body(device_type, steps), headers=h)
    assert r.status_code == 201, r.text
    assert [s["at"] for s in r.json()["steps"]] == ["06:00", "06:30", "22:00"]
    got = await client.get(f"{PROFILES}/{r.json()['id']}", headers=h)
    assert [s["command"] for s in got.json()["steps"]] == [
        "set_setpoint",
        "start_defrost",
        "set_setpoint",
    ]
    patched = await client.patch(
        f"{PROFILES}/{r.json()['id']}",
        json={"steps": [_step("23:00"), _step("01:00", value=-5)]},
        headers=h,
    )
    assert [s["at"] for s in patched.json()["steps"]] == ["01:00", "23:00"]


async def test_profile_patch_validates_steps_and_renames(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    profile = await _profile(client, h, await _typed(acme))
    url = f"{PROFILES}/{profile['id']}"
    bad = await client.patch(url, json={"steps": [_step(value=99)]}, headers=h)
    assert bad.status_code == 422
    assert bad.json()["error"]["details"]["errors"][0]["loc"] == ["body", "steps.0.params.value"]
    renamed = await client.patch(url, json={"name": "Day mode"}, headers=h)
    assert renamed.json()["name"] == "Day mode"
    assert len(renamed.json()["steps"]) == 1
    assert (await client.patch(url, json={}, headers=h)).status_code == 422


async def test_profile_name_unique_per_tenant(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    device_type = await _typed(acme)
    await _profile(client, h, device_type)
    again = await client.post(
        PROFILES, json={**_body(device_type), "name": "NIGHT MODE"}, headers=h
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "name_taken"


async def test_profile_device_type_immutable(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    profile = await _profile(client, h, await _typed(acme))
    other = await _typed(acme, "Other")
    r = await client.patch(
        f"{PROFILES}/{profile['id']}", json={"deviceTypeId": str(other.id)}, headers=h
    )
    assert r.status_code == 422, r.text
    got = await client.get(f"{PROFILES}/{profile['id']}", headers=h)
    assert got.json()["deviceTypeId"] == str(profile["deviceTypeId"])


async def test_profile_list_paginates(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    device_type = await _typed(acme)
    for name in ("a", "b", "c"):
        await _profile(client, h, device_type, name)
    first = await client.get(f"{PROFILES}?limit=2", headers=h)
    assert len(first.json()["items"]) == 2
    rest = await client.get(f"{PROFILES}?limit=2&cursor={first.json()['nextCursor']}", headers=h)
    assert len(rest.json()["items"]) == 1


async def test_profile_in_use_delete_409(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    zone = await make_zone(await make_site(acme))
    profile = await _profile(client, h, await _typed(acme))
    schedule = (await _schedule(client, h, zone, profile)).json()
    url = f"{PROFILES}/{profile['id']}"
    blocked = await client.delete(url, headers=h)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "profile_in_use"
    assert (await client.delete(f"{SCHEDULES}/{schedule['id']}", headers=h)).status_code == 204
    assert (await client.delete(url, headers=h)).status_code == 204
    assert (await client.get(url, headers=h)).status_code == 404


async def test_one_schedule_per_zone_409(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    zone = await make_zone(await make_site(acme))
    device_type = await _typed(acme)
    first = await _profile(client, h, device_type)
    second = await _profile(client, h, device_type, "Other")
    created = await _schedule(client, h, zone, first)
    assert created.status_code == 201, created.text
    assert created.json()["enabled"] is True
    assert created.json()["lastBoundaryAt"] is None
    dup = await _schedule(client, h, zone, second)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "zone_has_schedule"
    # Once deleted, the zone can be scheduled again.
    await client.delete(f"{SCHEDULES}/{created.json()['id']}", headers=h)
    assert (await _schedule(client, h, zone, second)).status_code == 201


async def test_schedule_get_list_and_filter(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site = await make_site(acme)
    z1, z2 = await make_zone(site, "Z1"), await make_zone(site, "Z2")
    profile = await _profile(client, h, await _typed(acme))
    s1 = (await _schedule(client, h, z1, profile)).json()
    await _schedule(client, h, z2, profile)
    assert set(s1) == {
        "id",
        "zoneId",
        "profileId",
        "enabled",
        "lastBoundaryAt",
        "createdAt",
        "updatedAt",
    }
    assert (await client.get(f"{SCHEDULES}/{s1['id']}", headers=h)).json() == s1
    assert len((await client.get(SCHEDULES, headers=h)).json()["items"]) == 2
    only = (await client.get(f"{SCHEDULES}?zoneId={z1.id}", headers=h)).json()["items"]
    assert [i["id"] for i in only] == [s1["id"]]


async def test_changing_profile_resets_boundary(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    zone = await make_zone(await make_site(acme))
    device_type = await _typed(acme)
    first = await _profile(client, h, device_type)
    second = await _profile(client, h, device_type, "Other")
    schedule = (await _schedule(client, h, zone, first)).json()
    url = f"{SCHEDULES}/{schedule['id']}"
    await owner_conn.execute(
        text("update zone_schedules set last_boundary_at = now() where id = :i"),
        {"i": schedule["id"]},
    )
    await owner_conn.commit()
    toggled = await client.patch(url, json={"enabled": False}, headers=h)
    assert toggled.json()["enabled"] is False
    assert toggled.json()["lastBoundaryAt"] is not None  # not a profile change
    moved = await client.patch(url, json={"profileId": second["id"]}, headers=h)
    assert moved.status_code == 200, moved.text
    assert moved.json()["profileId"] == second["id"]
    assert moved.json()["lastBoundaryAt"] is None
    assert (await client.patch(url, json={}, headers=h)).status_code == 422
    missing = await client.patch(url, json={"profileId": str(uuid.uuid4())}, headers=h)
    assert missing.status_code == 404


async def test_schedule_writes_admin_only(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    admin = await _headers(acme)
    operator = await _headers(acme, "operator")
    viewer = await _headers(acme, "viewer")
    zone = await make_zone(await make_site(acme))
    device_type = await _typed(acme)
    profile = await _profile(client, admin, device_type)
    schedule = (await _schedule(client, admin, zone, profile)).json()
    for h in (operator, viewer):
        assert (await client.post(PROFILES, json=_body(device_type), headers=h)).status_code == 403
        assert (
            await client.patch(f"{PROFILES}/{profile['id']}", json={"name": "x"}, headers=h)
        ).status_code == 403
        assert (await client.delete(f"{PROFILES}/{profile['id']}", headers=h)).status_code == 403
        assert (await _schedule(client, h, zone, profile)).status_code == 403
        assert (
            await client.patch(f"{SCHEDULES}/{schedule['id']}", json={"enabled": False}, headers=h)
        ).status_code == 403
        assert (await client.delete(f"{SCHEDULES}/{schedule['id']}", headers=h)).status_code == 403
        assert (await client.get(PROFILES, headers=h)).status_code == 200
        assert (await client.get(SCHEDULES, headers=h)).status_code == 200


async def test_service_key_cannot_hold_schedules_write(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    admin = await _headers(acme)
    r = await client.post(
        f"{API}/service-principals",
        json={"name": "k", "scopes": ["schedules:write"]},
        headers=admin,
    )
    assert r.status_code == 422, r.text
    _, key = await make_service_key(acme, scopes=("hierarchy:write",))
    r = await client.post(
        PROFILES, json=_body(await _typed(acme)), headers={"Authorization": f"Bearer {key}"}
    )
    assert r.status_code == 403


async def test_cross_tenant_zone_profile_and_type_404(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    other = await make_tenant("borealis")
    h = await _headers(acme)
    other_type = await _typed(other)
    other_zone = await make_zone(await make_site(other))
    other_profile = await _profile(client, await _headers(other), other_type)
    r = await client.post(PROFILES, json=_body(other_type), headers=h)
    assert r.status_code == 404
    own_zone = await make_zone(await make_site(acme))
    own_profile = await _profile(client, h, await _typed(acme))
    assert (await _schedule(client, h, other_zone, own_profile)).status_code == 404
    assert (await _schedule(client, h, own_zone, other_profile)).status_code == 404
    assert (await client.get(f"{PROFILES}/{other_profile['id']}", headers=h)).status_code == 404
    assert (
        await client.patch(f"{PROFILES}/{other_profile['id']}", json={"name": "x"}, headers=h)
    ).status_code == 404
    assert (await client.delete(f"{PROFILES}/{other_profile['id']}", headers=h)).status_code == 404


async def test_schedule_on_deleted_zone_or_profile_404(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    zone = await make_zone(await make_site(acme))
    profile = await _profile(client, h, await _typed(acme))
    await client.delete(f"{API}/zones/{zone.id}", headers=h)
    assert (await _schedule(client, h, zone, profile)).status_code == 404
    live = await make_zone(await make_site(acme, "other-site"), "Z")
    await client.delete(f"{PROFILES}/{profile['id']}", headers=h)
    assert (await _schedule(client, h, live, profile)).status_code == 404


async def _live_schedules(conn: AsyncConnection) -> int:
    return int(
        await conn.scalar(text("select count(*) from zone_schedules where deleted_at is null")) or 0
    )


async def test_zone_delete_removes_schedule(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site = await make_site(acme)
    zone, kept = await make_zone(site, "Z1"), await make_zone(site, "Z2")
    profile = await _profile(client, h, await _typed(acme))
    gone = (await _schedule(client, h, zone, profile)).json()
    stays = (await _schedule(client, h, kept, profile)).json()
    assert (await client.delete(f"{API}/zones/{zone.id}", headers=h)).status_code == 204
    assert (await client.get(f"{SCHEDULES}/{gone['id']}", headers=h)).status_code == 404
    assert (await client.get(f"{SCHEDULES}/{stays['id']}", headers=h)).status_code == 200
    assert await _live_schedules(owner_conn) == 1
    # The profile is free to delete only once the other schedule goes too.
    assert (await client.delete(f"{PROFILES}/{profile['id']}", headers=h)).status_code == 409


async def test_site_delete_removes_its_zones_schedules(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site: Site = await make_site(acme)
    other_site = await make_site(acme, "other")
    profile = await _profile(client, h, await _typed(acme))
    await _schedule(client, h, await make_zone(site, "Z1"), profile)
    await _schedule(client, h, await make_zone(site, "Z2"), profile)
    kept = (await _schedule(client, h, await make_zone(other_site, "Z3"), profile)).json()
    assert (await client.delete(f"{API}/sites/{site.id}", headers=h)).status_code == 204
    assert await _live_schedules(owner_conn) == 1
    assert (await client.get(f"{SCHEDULES}/{kept['id']}", headers=h)).status_code == 200
