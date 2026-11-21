"""Events on the broker lane: stored through the shared ingest service, in the push transaction."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.factories import make_service_key
from tests.test_broker_push import _device, _world, envelope, push

API = "/api/v1"


def _ts(**delta: float) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


def _payload(*events: dict[str, Any], **extra: Any) -> bytes:
    return json.dumps({"events": list(events), **extra}).encode()


async def _events(conn: AsyncConnection) -> list[Any]:
    result = await conn.execute(text("select * from events order by ts, id"))
    return list(result.mappings())


async def test_push_stores_events_once_on_redelivery(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    device = await _device(world)
    door = {"type": "door", "ts": _ts(minutes=1), "body": {"open": True, "n": 1.0}}
    payload = _payload(door, readings={"air.temperature": 4.5})

    first = await push(client, envelope(world.gateway.id, "dev-1", payload, message_id="m-1"))
    assert first.json()["result"] == "stored", first.text
    assert first.json()["accepted"] == 1
    assert first.json()["events"] == {"inserted": 1, "ignored": 0, "dropped": 0}
    [row] = await _events(owner_conn)
    assert (row["tenant_id"], row["device_id"], row["site_id"]) == (
        world.tenant.id,
        device.id,
        world.site.id,
    )
    assert (row["type"], row["source"]) == ("door", "broker")
    assert row["body"] == {"open": True, "n": 1.0}

    # The same event under a new message id (a device resend): one row, counted ignored.
    again = await push(client, envelope(world.gateway.id, "dev-1", payload, message_id="m-2"))
    assert again.json()["events"] == {"inserted": 0, "ignored": 1, "dropped": 0}
    assert len(await _events(owner_conn)) == 1

    receptions = (
        await owner_conn.execute(
            text(
                "select events_inserted, events_ignored, events_dropped from receptions "
                "order by received_at, message_id"
            )
        )
    ).all()
    assert sorted(tuple(r) for r in receptions) == [(0, 1, 0), (1, 0, 0)]


async def test_events_only_message_is_stored(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    await _device(world)
    payload = _payload({"type": "door", "ts": _ts(minutes=1), "body": {}})
    r = await push(client, envelope(world.gateway.id, "dev-1", payload))
    assert r.json()["result"] == "stored"
    assert (r.json()["accepted"], r.json()["events"]["inserted"]) == (0, 1)


async def test_decoder_dropped_events_are_counted_and_rest_lands(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    await _device(world)
    good = {"type": "door", "ts": _ts(minutes=1), "body": {"n": 1}}
    naive = {"type": "door", "ts": "2026-05-01T11:00:00", "body": {}}
    payload = _payload(naive, good, readings={"air.temperature": 4.5})
    r = await push(client, envelope(world.gateway.id, "dev-1", payload))
    assert r.json()["accepted"] == 1
    assert r.json()["events"] == {"inserted": 1, "ignored": 0, "dropped": 1}
    [reception] = (
        await owner_conn.execute(text("select events_inserted, events_dropped from receptions"))
    ).all()
    assert tuple(reception) == (1, 1)


async def test_broker_snapshot_foreign_key_dropped_not_rejected(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    device = await _device(world)
    other = await _world("borealis", decoder="passthrough")
    other_device = await _device(other)
    foreign = f"t/{other.tenant.id}/d/{other_device.id}/2026/11/21/a.png"
    own = f"t/{world.tenant.id}/d/{device.id}/2026/11/21/a.png"
    bad = {"type": "snapshot", "ts": _ts(minutes=1), "body": {"key": foreign}}
    good = {"type": "snapshot", "ts": _ts(minutes=2), "body": {"key": own}}
    r = await push(client, envelope(world.gateway.id, "dev-1", _payload(bad, good)))
    assert r.status_code == 200
    assert r.json()["result"] == "stored"
    assert r.json()["events"] == {"inserted": 1, "ignored": 0, "dropped": 1}
    [row] = await _events(owner_conn)
    assert row["body"]["key"] == own


async def test_same_event_over_rest_and_broker_stored_once(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    device = await _device(world)
    _, key = await make_service_key(world.tenant, scopes=("events:write",), name="ev")
    event = {"type": "door", "ts": _ts(minutes=1), "body": {"open": True}}
    rest = await client.post(
        f"{API}/devices/{device.id}/events",
        json={"events": [event]},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert rest.json() == {"inserted": 1, "ignored": 0, "dropped": 0}

    r = await push(client, envelope(world.gateway.id, "dev-1", _payload(event)))
    assert r.json()["events"] == {"inserted": 0, "ignored": 1, "dropped": 0}
    [row] = await _events(owner_conn)
    assert row["source"] == "rest"


async def test_empty_events_list_is_stored_with_zero_counts(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    await _device(world)
    r = await push(client, envelope(world.gateway.id, "dev-1", _payload()))
    assert r.json()["result"] == "stored"
    assert r.json()["accepted"] == 0
    assert r.json()["events"] == {"inserted": 0, "ignored": 0, "dropped": 0}


async def test_invalid_readings_fail_the_message_valid_events_not_stored(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    await _device(world)
    good = {"type": "door", "ts": _ts(minutes=1), "body": {}}
    r = await push(
        client, envelope(world.gateway.id, "dev-1", _payload(good, readings="not an object"))
    )
    assert (r.json()["result"], r.json()["reason"]) == ("dropped", "decode_error")
    assert await _events(owner_conn) == []


async def test_events_message_redelivered_is_duplicate(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    await _device(world)
    body = envelope(
        world.gateway.id,
        "dev-1",
        _payload({"type": "door", "ts": _ts(minutes=1), "body": {"n": 1}}),
    )
    assert (await push(client, body)).json()["events"]["inserted"] == 1
    assert (await push(client, body)).json()["result"] == "duplicate"
    assert len(await _events(owner_conn)) == 1
