import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.catalogue.routes_device_types import DeviceTypeUpdate, update_device_type
from sentrel.db.session import tenant_session
from sentrel.errors import AppError
from sentrel.identity.principal import ROLE_SCOPES, Principal
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import DEFAULT_CHANNELS, make_device_type, make_tenant, make_user

TYPES = "/api/v1/device-types"
CHANNELS: list[dict[str, Any]] = [
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "door.open", "dataType": "boolean"},
]


def _new(**overrides: Any) -> dict[str, Any]:
    return {"name": "Room sensor", "channels": CHANNELS, **overrides}


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def test_create_get_list_patch_delete(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = await client.post(TYPES, json=_new(name="  Room sensor  "), headers=h)
    assert created.status_code == 201
    body = created.json()
    assert body["name"] == "Room sensor"
    assert body["description"] is None
    assert body["decoder"] == "passthrough"
    assert {"id", "createdAt", "updatedAt"} <= body.keys()
    type_id = body["id"]

    assert (await client.get(f"{TYPES}/{type_id}", headers=h)).json()["id"] == type_id
    listed = (await client.get(TYPES, headers=h)).json()
    assert [i["id"] for i in listed["items"]] == [type_id]

    new_channels = [{"key": "setpoint", "dataType": "integer", "unit": "K"}]
    patched = await client.patch(
        f"{TYPES}/{type_id}",
        json={"name": "Thermostat", "description": "wall unit", "channels": new_channels},
        headers=h,
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Thermostat"
    assert patched.json()["description"] == "wall unit"
    assert patched.json()["channels"] == new_channels
    cleared = await client.patch(f"{TYPES}/{type_id}", json={"description": None}, headers=h)
    assert cleared.json()["description"] is None
    assert cleared.json()["channels"] == new_channels

    for bad in ({}, {"name": None}, {"channels": None}, {"decoder": None}):
        r = await client.patch(f"{TYPES}/{type_id}", json=bad, headers=h)
        assert r.status_code == 422, bad

    assert (await client.delete(f"{TYPES}/{type_id}", headers=h)).status_code == 204
    assert (await client.get(f"{TYPES}/{type_id}", headers=h)).status_code == 404
    assert (await client.get(TYPES, headers=h)).json()["items"] == []


async def test_channels_round_trip_in_order_with_units(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    channels = [
        {"key": "z.last", "dataType": "string", "unit": None},
        {"key": "a.first", "dataType": "integer", "unit": "pcs"},
        {"key": "m", "dataType": "number", "unit": "°C"},
    ]
    created = await client.post(TYPES, json=_new(channels=channels), headers=h)
    assert created.status_code == 201
    assert created.json()["channels"] == channels
    fetched = await client.get(f"{TYPES}/{created.json()['id']}", headers=h)
    assert fetched.json()["channels"] == channels
    padded = await client.post(
        TYPES,
        json=_new(name="Other", channels=[{"key": "k", "dataType": "number", "unit": "  mm "}]),
        headers=h,
    )
    assert padded.json()["channels"][0]["unit"] == "mm"


async def test_typed_schema_is_in_openapi(client: httpx.AsyncClient) -> None:
    schemas = (await client.get("/api/v1/openapi.json")).json()["components"]["schemas"]
    spec = schemas["ChannelSpec"]
    assert spec["properties"]["dataType"]["enum"] == ["number", "integer", "boolean", "string"]


@pytest.mark.parametrize(
    "key", ["Air.Temp", "a..b", "a.b.c", "1abc", "", "a" * 33, "a." + "b" * 33, ".a", "a."]
)
async def test_invalid_channel_keys_are_422(client: httpx.AsyncClient, key: str) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(
        TYPES, json=_new(channels=[{"key": key, "dataType": "number"}]), headers=h
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


async def test_unknown_data_type_is_422(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(TYPES, json=_new(channels=[{"key": "a", "dataType": "float"}]), headers=h)
    assert r.status_code == 422


async def test_duplicate_channel_key_is_422_naming_it(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    dup = [
        {"key": "air.temperature", "dataType": "number"},
        {"key": "air.temperature", "dataType": "integer"},
    ]
    r = await client.post(TYPES, json=_new(channels=dup), headers=h)
    assert r.status_code == 422
    assert "air.temperature" in str(r.json()["error"]["details"])


async def test_zero_or_101_channels_is_422(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    assert (await client.post(TYPES, json=_new(channels=[]), headers=h)).status_code == 422
    many = [{"key": f"c{i}", "dataType": "number"} for i in range(101)]
    assert (await client.post(TYPES, json=_new(channels=many), headers=h)).status_code == 422
    assert (await client.post(TYPES, json=_new(channels=many[:100]), headers=h)).status_code == 201


async def test_unknown_decoder_is_422_and_default_is_passthrough(
    client: httpx.AsyncClient,
) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(TYPES, json=_new(decoder="nope"), headers=h)
    assert r.status_code == 422
    assert "coldroom_v1" in r.text and "passthrough" in r.text
    ok = await client.post(TYPES, json=_new(), headers=h)
    assert ok.json()["decoder"] == "passthrough"
    r = await client.patch(f"{TYPES}/{ok.json()['id']}", json={"decoder": "nope"}, headers=h)
    assert r.status_code == 422


async def test_coldroom_v1_decoder_is_accepted(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(TYPES, json=_new(decoder="coldroom_v1"), headers=h)
    assert r.status_code == 201
    assert r.json()["decoder"] == "coldroom_v1"


async def test_duplicate_name_is_409_case_insensitive_and_reusable_after_delete(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    first = await client.post(TYPES, json=_new(name="Room sensor"), headers=h)
    dup = await client.post(TYPES, json=_new(name="ROOM SENSOR"), headers=h)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "name_taken"
    other = await client.post(TYPES, json=_new(name="Other"), headers=h)
    r = await client.patch(f"{TYPES}/{other.json()['id']}", json={"name": "room sensor"}, headers=h)
    assert r.status_code == 409
    assert (await client_b.post(TYPES, json=_new(name="Room sensor"))).status_code == 201
    assert (await client.delete(f"{TYPES}/{first.json()['id']}", headers=h)).status_code == 204
    assert (await client.post(TYPES, json=_new(name="room sensor"), headers=h)).status_code == 201


async def test_patch_rejects_unknown_fields_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = await client.post(TYPES, json=_new(), headers=h)
    r = await client.patch(
        f"{TYPES}/{created.json()['id']}", json={"tenantId": str(uuid.uuid4())}, headers=h
    )
    assert r.status_code == 422


async def test_viewer_can_read_but_not_write(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    device_type = await make_device_type(acme)
    h = await _headers(acme, "viewer")
    url = f"{TYPES}/{device_type.id}"
    assert (await client.get(TYPES, headers=h)).status_code == 200
    assert (await client.get(url, headers=h)).json()["channels"] == DEFAULT_CHANNELS
    for r in (
        await client.post(TYPES, json=_new(name="X"), headers=h),
        await client.patch(url, json={"name": "X"}, headers=h),
        await client.delete(url, headers=h),
    ):
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "forbidden"


async def test_other_tenants_type_is_404_on_get_patch_delete_and_unchanged(
    client_b: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    device_type = await make_device_type(acme, "Room sensor")
    url = f"{TYPES}/{device_type.id}"
    for r in (
        await client_b.get(url),
        await client_b.patch(url, json={"name": "Hijacked"}),
        await client_b.delete(url),
    ):
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
    assert (await client_b.get(TYPES)).json()["items"] == []
    row = (
        await owner_conn.execute(
            text("select name, deleted_at from device_types where id = :id"),
            {"id": device_type.id},
        )
    ).one()
    assert row.name == "Room sensor"
    assert row.deleted_at is None


RULES: list[dict[str, Any]] = [
    {"key": "too_warm", "condition": "air.temperature > 8", "severity": "critical"},
    {"key": "door_open", "condition": "door.open == true"},
]


async def test_type_create_with_rules_and_silence_settings(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(
        TYPES,
        json=_new(alarmRules=RULES, reportingIntervalSeconds=60, staleAfterSeconds=300),
        headers=h,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["alarmRules"] == [
        {"key": "too_warm", "condition": "air.temperature > 8", "severity": "critical"},
        {"key": "door_open", "condition": "door.open == true", "severity": "warning"},
    ]
    assert (body["reportingIntervalSeconds"], body["staleAfterSeconds"]) == (60, 300)
    got = (await client.get(f"{TYPES}/{body['id']}", headers=h)).json()
    assert got["alarmRules"] == body["alarmRules"]
    plain = (await client.post(TYPES, json=_new(name="Plain"), headers=h)).json()
    assert plain["alarmRules"] == []
    assert plain["reportingIntervalSeconds"] is None and plain["staleAfterSeconds"] is None


async def test_type_rejects_bad_rules_naming_the_rule(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    bad = [{"key": "broken", "condition": "air.temperature == 8.5"}]
    r = await client.post(TYPES, json=_new(alarmRules=bad), headers=h)
    assert r.status_code == 422
    assert "broken" in r.text


async def test_type_rejects_stale_after_below_interval(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(
        TYPES, json=_new(reportingIntervalSeconds=120, staleAfterSeconds=60), headers=h
    )
    assert r.status_code == 422
    ok = await client.post(
        TYPES, json=_new(reportingIntervalSeconds=120, staleAfterSeconds=120), headers=h
    )
    assert ok.status_code == 201
    made = (await client.post(TYPES, json=_new(name="B"), headers=h)).json()
    r = await client.patch(
        f"{TYPES}/{made['id']}",
        json={"reportingIntervalSeconds": 120, "staleAfterSeconds": 60},
        headers=h,
    )
    assert r.status_code == 422
    # One field alone is checked against the stored other one.
    await client.patch(f"{TYPES}/{made['id']}", json={"reportingIntervalSeconds": 120}, headers=h)
    r = await client.patch(f"{TYPES}/{made['id']}", json={"staleAfterSeconds": 60}, headers=h)
    assert r.status_code == 422


@pytest.mark.parametrize("field", ["reportingIntervalSeconds", "staleAfterSeconds"])
@pytest.mark.parametrize("value", [0, -5, 9])
async def test_type_rejects_out_of_range_interval(
    client: httpx.AsyncClient, field: str, value: int
) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(TYPES, json=_new(**{field: value}), headers=h)
    assert r.status_code == 422


async def test_patch_channels_removing_ruled_channel_is_422(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    made = (await client.post(TYPES, json=_new(alarmRules=RULES), headers=h)).json()
    r = await client.patch(
        f"{TYPES}/{made['id']}",
        json={"channels": [{"key": "air.temperature", "dataType": "number"}]},
        headers=h,
    )
    assert r.status_code == 422
    assert "door_open" in r.text
    # Dropping the rule in the same PATCH makes it valid.
    r = await client.patch(
        f"{TYPES}/{made['id']}",
        json={
            "channels": [{"key": "air.temperature", "dataType": "number"}],
            "alarmRules": [RULES[0]],
        },
        headers=h,
    )
    assert r.status_code == 200, r.text
    # A data type change that breaks a stored rule is refused too.
    r = await client.patch(
        f"{TYPES}/{made['id']}",
        json={"channels": [{"key": "air.temperature", "dataType": "string"}]},
        headers=h,
    )
    assert r.status_code == 422


async def test_patch_rules_only(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    made = (
        await client.post(
            TYPES, json=_new(alarmRules=RULES, reportingIntervalSeconds=60), headers=h
        )
    ).json()
    new = [{"key": "cold", "condition": "air.temperature <= -18.5", "severity": "major"}]
    r = await client.patch(f"{TYPES}/{made['id']}", json={"alarmRules": new}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["alarmRules"] == new
    assert r.json()["reportingIntervalSeconds"] == 60
    r = await client.patch(
        f"{TYPES}/{made['id']}", json={"reportingIntervalSeconds": None}, headers=h
    )
    assert r.json()["reportingIntervalSeconds"] is None
    assert r.json()["alarmRules"] == new
    r = await client.patch(f"{TYPES}/{made['id']}", json={"alarmRules": None}, headers=h)
    assert r.status_code == 422
    r = await client.patch(f"{TYPES}/{made['id']}", json={"alarmRules": []}, headers=h)
    assert r.status_code == 200 and r.json()["alarmRules"] == []


async def test_interval_upper_bound_but_stale_after_has_none(
    client: httpx.AsyncClient,
) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(TYPES, json=_new(reportingIntervalSeconds=86401), headers=h)
    assert r.status_code == 422
    r = await client.post(TYPES, json=_new(staleAfterSeconds=172800), headers=h)
    assert r.status_code == 201 and r.json()["staleAfterSeconds"] == 172800
    r = await client.post(
        TYPES,
        json=_new(name="Hourly", reportingIntervalSeconds=3600, staleAfterSeconds=172800),
        headers=h,
    )
    assert r.status_code == 201, r.text
    assert r.json()["staleAfterSeconds"] == 172800


def _raw(body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """Send ``body`` with ASCII escapes, so a lone surrogate reaches the server as JSON."""
    return {"content": json.dumps(body), "headers": {**headers, "content-type": "application/json"}}


@pytest.mark.parametrize(
    "condition",
    [
        "air.temperature > \ud800",
        "air.temperature > \u0663",
        "air.temperature > 8\x00",
        "air.temperature" + " " * 190 + "> 8",
    ],
)
async def test_bad_condition_text_is_422_on_create_and_patch(
    client: httpx.AsyncClient, condition: str
) -> None:
    h = await _headers(await make_tenant("acme"))
    bad = [{"key": "broken", "condition": condition}]
    r = await client.post(TYPES, **_raw(_new(alarmRules=bad), h))
    assert r.status_code == 422, r.text
    made = (await client.post(TYPES, json=_new(), headers=h)).json()
    r = await client.patch(f"{TYPES}/{made['id']}", **_raw({"alarmRules": bad}, h))
    assert r.status_code == 422, r.text
    got = (await client.get(f"{TYPES}/{made['id']}", headers=h)).json()
    assert got["alarmRules"] == []


async def test_stale_after_has_a_storage_upper_bound(client: httpx.AsyncClient) -> None:
    h = await _headers(await make_tenant("acme"))
    r = await client.post(TYPES, json=_new(staleAfterSeconds=2**31), headers=h)
    assert r.status_code == 422, r.text
    r = await client.post(TYPES, json=_new(staleAfterSeconds=2**31 - 1), headers=h)
    assert r.status_code == 201, r.text
    made = r.json()["id"]
    r = await client.patch(f"{TYPES}/{made}", json={"staleAfterSeconds": 2**31}, headers=h)
    assert r.status_code == 422, r.text


async def test_silence_only_patch_locks_the_type(owner_conn: AsyncConnection) -> None:
    """Two silence-only PATCHes on one type queue on its row, so the second checks the interval
    against staleAfter as the first committed them (a 422, not a constraint violation)."""
    tenant = await make_tenant("acme")
    device_type = await make_device_type(tenant)
    await owner_conn.execute(
        text(
            "update device_types set reporting_interval_seconds = 60, stale_after_seconds = 900 "
            "where id = :t"
        ),
        {"t": device_type.id},
    )
    principal = Principal(
        kind="user",
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        scopes=ROLE_SCOPES["admin"],
        platform_admin=False,
    )

    async def second(pid_ready: asyncio.Future[int]) -> Any:
        async with tenant_session(tenant.id) as db:
            pid = (await db.execute(text("select pg_backend_pid()"))).scalar_one()
            pid_ready.set_result(int(pid))
            body = DeviceTypeUpdate.model_validate({"staleAfterSeconds": 300})
            return await update_device_type(device_type.id, body, principal, db)

    async with tenant_session(tenant.id) as t1:
        body = DeviceTypeUpdate.model_validate({"reportingIntervalSeconds": 600})
        await update_device_type(device_type.id, body, principal, t1)
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(second(ready))
        async with asyncio.timeout(10):
            pid = await ready
            while True:
                waiting = await owner_conn.execute(
                    text("select exists(select 1 from pg_locks where pid = :p and not granted)"),
                    {"p": pid},
                )
                if waiting.scalar_one():
                    break
                assert not task.done(), "the second PATCH finished without waiting for the first"
                await asyncio.sleep(0)
    async with asyncio.timeout(10):
        with pytest.raises(AppError) as caught:
            await task
    assert caught.value.status == 422
    row = (
        await owner_conn.execute(
            text(
                "select reporting_interval_seconds, stale_after_seconds from device_types "
                "where id = :t"
            ),
            {"t": device_type.id},
        )
    ).one()
    assert tuple(row) == (600, 900)


COMMANDS: list[dict[str, Any]] = [
    {
        "name": "set_setpoint",
        "params": [{"key": "value", "dataType": "number", "min": -30.0, "max": 10.0}],
        "description": "Change the target temperature",
    },
    {"name": "start_defrost", "params": [], "description": None},
]


async def test_device_type_commands_round_trip_and_default_empty(
    client: httpx.AsyncClient,
) -> None:
    h = await _headers(await make_tenant("acme"))
    plain = (await client.post(TYPES, json=_new(name="Plain"), headers=h)).json()
    assert plain["commands"] == []
    r = await client.post(TYPES, json=_new(commands=COMMANDS), headers=h)
    assert r.status_code == 201, r.text
    made = r.json()
    assert made["commands"] == COMMANDS
    got = (await client.get(f"{TYPES}/{made['id']}", headers=h)).json()
    assert got["commands"] == COMMANDS
    r = await client.patch(f"{TYPES}/{made['id']}", json={"commands": COMMANDS[1:]}, headers=h)
    assert r.status_code == 200 and r.json()["commands"] == COMMANDS[1:]
    r = await client.patch(f"{TYPES}/{made['id']}", json={"commands": None}, headers=h)
    assert r.status_code == 422
    dup = [{"name": "a"}, {"name": "a"}]
    assert (await client.post(TYPES, json=_new(commands=dup), headers=h)).status_code == 422
