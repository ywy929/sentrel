"""A device's channels follow its type: a PATCH of the type's channels resyncs every live device."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.db.session import tenant_session
from sentrel.telemetry.ingest import Sample, ingest_samples
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    DEFAULT_CHANNELS,
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

DEVICES = "/api/v1/devices"
TYPES = "/api/v1/device-types"
TIMEOUT = 10  # seconds; a safety net only, never the synchronisation mechanism


async def _headers(tenant: Tenant) -> dict[str, str]:
    user = await make_user(f"admin@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(user, tenant)


def _sorted(channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(({"unit": None, **c} for c in channels), key=lambda c: c["key"])


async def _channels(client: httpx.AsyncClient, device_id: UUID, h: dict[str, str]) -> Any:
    r = await client.get(f"{DEVICES}/{device_id}", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["channels"]


async def _rows(conn: AsyncConnection, device_id: UUID) -> list[tuple[str, str, str | None]]:
    result = await conn.execute(
        text("select key, data_type, unit from channels where device_id = :d order by key"),
        {"d": device_id},
    )
    return [(r.key, r.data_type, r.unit) for r in result]


async def _patch_channels(
    client: httpx.AsyncClient, type_id: UUID, channels: list[dict[str, Any]], h: dict[str, str]
) -> None:
    r = await client.patch(f"{TYPES}/{type_id}", json={"channels": channels}, headers=h)
    assert r.status_code == 200, r.text


async def _setup() -> tuple[Tenant, Any, Any, dict[str, str]]:
    acme = await make_tenant("acme")
    zone = await make_zone(await make_site(acme))
    device_type = await make_device_type(acme)
    return acme, zone, device_type, await _headers(acme)


async def test_added_channel_appears_on_every_live_device(client: httpx.AsyncClient) -> None:
    acme, zone, device_type, h = await _setup()
    devices = [await make_device(zone, device_type, f"dev-{i}", f"D{i}") for i in range(3)]
    other_type = await make_device_type(acme, "Other", [{"key": "level", "dataType": "integer"}])
    bystander = await make_device(zone, other_type, "other", "Other")
    new = [*DEFAULT_CHANNELS, {"key": "battery", "dataType": "integer", "unit": "%"}]
    await _patch_channels(client, device_type.id, new, h)
    for device in devices:
        assert await _channels(client, device.id, h) == _sorted(new)
    assert await _channels(client, bystander.id, h) == [
        {"key": "level", "dataType": "integer", "unit": None}
    ]


async def test_removed_channel_disappears_from_every_device(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, zone, device_type, h = await _setup()
    devices = [await make_device(zone, device_type, f"dev-{i}", f"D{i}") for i in range(2)]
    kept = [c for c in DEFAULT_CHANNELS if c["key"] != "door.open"]
    await _patch_channels(client, device_type.id, kept, h)
    for device in devices:
        assert await _channels(client, device.id, h) == _sorted(kept)
    gone = await owner_conn.execute(text("select count(*) from channels where key = 'door.open'"))
    assert gone.scalar_one() == 0  # hard-deleted, not hidden


async def test_changed_data_type_and_unit_apply_to_existing_devices(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, zone, device_type, h = await _setup()
    devices = [await make_device(zone, device_type, f"dev-{i}", f"D{i}") for i in range(2)]
    before = {d.id: await _rows(owner_conn, d.id) for d in devices}
    ids_before = await owner_conn.execute(
        text("select id from channels where key = 'air.temperature' order by id")
    )
    kept_ids = list(ids_before.scalars())
    changed = [
        {"key": "air.temperature", "dataType": "integer", "unit": "K"},
        {"key": "air.humidity", "dataType": "number"},  # unit removed
        {"key": "door.open", "dataType": "string", "unit": "state"},
    ]
    await _patch_channels(client, device_type.id, changed, h)
    for device in devices:
        assert before[device.id] != await _rows(owner_conn, device.id)
        assert await _rows(owner_conn, device.id) == [
            ("air.humidity", "number", None),
            ("air.temperature", "integer", "K"),
            ("door.open", "string", "state"),
        ]
        assert await _channels(client, device.id, h) == _sorted(changed)
    ids_after = await owner_conn.execute(
        text("select id from channels where key = 'air.temperature' order by id")
    )
    assert list(ids_after.scalars()) == kept_ids  # updated in place, not recreated


async def test_patch_without_channels_leaves_device_channels_alone(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, zone, device_type, h = await _setup()
    device = await make_device(zone, device_type)
    before = await _rows(owner_conn, device.id)
    r = await client.patch(f"{TYPES}/{device_type.id}", json={"name": "Renamed"}, headers=h)
    assert r.status_code == 200
    assert await _rows(owner_conn, device.id) == before


async def test_deleted_devices_are_not_resynced(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, zone, device_type, h = await _setup()
    live = await make_device(zone, device_type, "live", "Live")
    deleted = await make_device(zone, device_type, "gone", "Gone")
    assert (await client.delete(f"{DEVICES}/{deleted.id}", headers=h)).status_code == 204
    before = await _rows(owner_conn, deleted.id)
    new = [{"key": "setpoint", "dataType": "number", "unit": "°C"}]
    await _patch_channels(client, device_type.id, new, h)
    assert await _rows(owner_conn, deleted.id) == before
    assert await _rows(owner_conn, live.id) == [("setpoint", "number", "°C")]


async def test_device_created_during_type_change_gets_the_new_channels(
    client: httpx.AsyncClient, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    """A transaction holds the type FOR UPDATE and changes its channels. A device POST must
    wait for it, then build its channels from the committed list: the new set, never a mix."""
    _, zone, device_type, h = await _setup()
    new = [
        {"key": "air.temperature", "dataType": "integer", "unit": "K"},
        {"key": "setpoint", "dataType": "number", "unit": "°C"},
    ]
    body = {
        "zoneId": str(zone.id),
        "deviceTypeId": str(device_type.id),
        "externalId": "dev-1",
        "name": "Device 1",
    }
    holder = await owner_engine.execution_options(isolation_level="READ COMMITTED").connect()
    request: asyncio.Task[httpx.Response] | None = None
    try:
        async with holder.begin():
            await holder.execute(text("select set_config('app.scope', 'system', true)"))
            holder_pid = (await holder.execute(text("select pg_backend_pid()"))).scalar_one()
            await holder.execute(
                text("select id from device_types where id = :id for update"),
                {"id": device_type.id},
            )
            await holder.execute(
                text("update device_types set channels = cast(:c as jsonb) where id = :id"),
                {"c": json.dumps(new), "id": device_type.id},
            )
            request = asyncio.create_task(client.post(DEVICES, json=body, headers=h))
            async with asyncio.timeout(TIMEOUT):
                while True:
                    # Only a backend waiting on the holder counts, not any lock in the cluster.
                    blocked = await owner_conn.execute(
                        text(
                            "select exists(select 1 from pg_stat_activity "
                            "where :holder = any(pg_blocking_pids(pid)))"
                        ),
                        {"holder": holder_pid},
                    )
                    if blocked.scalar_one():
                        break
                    assert not request.done(), "the device POST did not wait for the type lock"
                    await asyncio.sleep(0.01)
        response = await asyncio.wait_for(request, timeout=TIMEOUT)
    finally:
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await holder.close()
    assert response.status_code == 201, response.text
    assert response.json()["channels"] == _sorted(new)
    assert await _rows(owner_conn, UUID(response.json()["id"])) == [
        ("air.temperature", "integer", "K"),
        ("setpoint", "number", "°C"),
    ]


async def test_changed_data_type_or_dropped_key_clears_latest_value(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    """A latest value stored under the old data type (or for a dropped key) is deleted, so a
    read never shows it under the new type and a re-added key starts empty."""
    acme, zone, device_type, h = await _setup()
    device = await make_device(zone, device_type)
    other_type = await make_device_type(acme, "Other")
    untouched = await make_device(zone, other_type, "dev-other", "Other")
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    readings = {"air.temperature": 21.5, "air.humidity": 40, "door.open": True}
    for d in (device, untouched):
        async with tenant_session(acme.id) as db:
            await ingest_samples(
                db, device=d, samples=[Sample(ts, readings)], now=datetime.now(UTC)
            )

    await _patch_channels(
        client,
        device_type.id,
        [
            {"key": "air.temperature", "dataType": "integer", "unit": "°C"},
            {"key": "air.humidity", "dataType": "number", "unit": "%"},
        ],
        h,
    )

    async def latest_keys(device_id: UUID) -> list[str]:
        result = await owner_conn.execute(
            text(
                "select channel_key from telemetry_latest where device_id = :d order by channel_key"
            ),
            {"d": device_id},
        )
        return list(result.scalars())

    assert await latest_keys(device.id) == ["air.humidity"]
    assert await latest_keys(untouched.id) == ["air.humidity", "air.temperature", "door.open"]
    r = await client.get(f"{DEVICES}/{device.id}/telemetry/latest", headers=h)
    values = {x["key"]: x["value"] for x in r.json()["readings"]}
    assert values == {"air.humidity": 40.0, "air.temperature": None}

    await _patch_channels(client, device_type.id, DEFAULT_CHANNELS, h)
    r = await client.get(f"{DEVICES}/{device.id}/telemetry/latest", headers=h)
    values = {x["key"]: x["value"] for x in r.json()["readings"]}
    assert values == {"air.humidity": 40.0, "air.temperature": None, "door.open": None}


async def test_type_change_waits_for_ingest_instead_of_deadlocking(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    """An ingest share-locks the device's type before it reads channels or writes latest
    values. A type change holds the type FOR UPDATE while it deletes stale latest values, so
    it must wait at the type lock, before touching any latest row: the two can then never
    lock latest rows in opposite orders."""
    acme, zone, device_type, h = await _setup()
    device = await make_device(zone, device_type)
    readings = {"air.temperature": 21.5, "air.humidity": 40}
    earlier = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    async with tenant_session(acme.id) as db:
        await ingest_samples(db, device=device, samples=[Sample(earlier, readings)], now=earlier)
    kept = [c for c in DEFAULT_CHANNELS if c["key"] != "air.humidity"]

    request: asyncio.Task[httpx.Response] | None = None
    try:
        async with tenant_session(acme.id) as ingest:
            ingest_pid = (await ingest.execute(text("select pg_backend_pid()"))).scalar_one()
            later = earlier + timedelta(minutes=1)
            result = await ingest_samples(
                ingest, device=device, samples=[Sample(later, readings)], now=later
            )
            assert result.accepted == 2  # both keys' latest rows are now locked by this ingest
            request = asyncio.create_task(
                client.patch(f"{TYPES}/{device_type.id}", json={"channels": kept}, headers=h)
            )
            async with asyncio.timeout(TIMEOUT):
                while True:
                    blocked = await owner_conn.execute(
                        text(
                            "select pid from pg_stat_activity "
                            "where :holder = any(pg_blocking_pids(pid))"
                        ),
                        {"holder": ingest_pid},
                    )
                    waiting = blocked.scalars().all()
                    if waiting:
                        break
                    assert not request.done(), "the type change did not wait for the ingest"
                    await asyncio.sleep(0.01)
            # Query text of another role is hidden, so read the waiter's locks instead: it
            # waits on the type row and has not yet touched any latest value.
            [waiter] = waiting
            locks = await owner_conn.execute(
                text(
                    "select locktype, relation::regclass::text as relation from pg_locks "
                    "where pid = :pid and relation is not null"
                ),
                {"pid": waiter},
            )
            held = {(r.locktype, r.relation) for r in locks}
            assert ("tuple", "device_types") in held, held
            assert not any(relation.startswith("telemetry") for _, relation in held), held
        response = await asyncio.wait_for(request, timeout=TIMEOUT)
    finally:
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
    assert response.status_code == 200, response.text
    latest = await owner_conn.execute(
        text("select channel_key from telemetry_latest where device_id = :d order by 1"),
        {"d": device.id},
    )
    assert list(latest.scalars()) == ["air.temperature"]
