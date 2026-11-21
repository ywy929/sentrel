"""The push route: one Pub/Sub-shaped envelope per MQTT message, under the ack contract.

``200`` for every outcome the message decides (stored, dropped, duplicate), ``401`` only for
a bad caller secret, ``5xx`` only for a transient failure, after which nothing is half-written.
"""

import asyncio
import base64
import hashlib
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from sentrel.broker import routes_push
from sentrel.catalogue.models import DeviceType
from sentrel.db.session import system_session
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Site, Zone
from sentrel.telemetry import partitions
from sentrel.telemetry.decoders import encode_coldroom_v1
from sentrel.telemetry.receptions import Reception
from sentrel.tenancy.models import Tenant
from tests.conftest import TEST_BROKER_AUTH_SECRET, TEST_FORWARDER_SECRET
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_zone,
)

PUSH = "/internal/broker/push"
FORWARDER = {"Authorization": f"Bearer {TEST_FORWARDER_SECRET}"}
TIMEOUT = 10  # seconds; a safety net only
COLDROOM = encode_coldroom_v1(temperature=-18.5, humidity=62.3, door_open=True)


def _received_at() -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)


def envelope(
    gateway_id: uuid.UUID | str,
    external_id: str,
    payload: bytes,
    *,
    received_at: datetime | str | None = None,
    message_id: str = "m-1",
    urlsafe: bool = False,
    **extra_attributes: str,
) -> dict[str, Any]:
    """A Pub/Sub push envelope, the way the forwarder builds one."""
    when = received_at if received_at is not None else _received_at()
    encode = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    return {
        "message": {
            "data": encode(payload).decode("ascii"),
            "messageId": message_id,
            "publishTime": datetime.now(UTC).isoformat(),
            "attributes": {
                "gatewayId": str(gateway_id),
                "externalId": external_id,
                "receivedAt": when if isinstance(when, str) else when.isoformat(),
                **extra_attributes,
            },
        },
        "subscription": "sentrel-uplink",
    }


async def push(client: httpx.AsyncClient, body: dict[str, Any] | bytes) -> httpx.Response:
    if isinstance(body, bytes):
        return await client.post(PUSH, content=body, headers=FORWARDER)
    return await client.post(PUSH, json=body, headers=FORWARDER)


class World:
    def __init__(
        self, tenant: Tenant, site: Site, zone: Zone, gateway: Gateway, device_type: DeviceType
    ) -> None:
        self.tenant = tenant
        self.site = site
        self.zone = zone
        self.gateway = gateway
        self.device_type = device_type


async def _world(slug: str = "acme", decoder: str = "coldroom_v1") -> World:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site)
    device_type = await make_device_type(tenant, decoder=decoder)
    return World(tenant, site, zone, gateway, device_type)


async def _device(world: World, external_id: str = "dev-1") -> Device:
    return await make_device(world.zone, world.device_type, external_id, gateway=world.gateway)


async def _receptions(conn: AsyncConnection) -> list[Any]:
    result = await conn.execute(text("select * from receptions order by received_at"))
    return list(result.mappings())


async def _count(conn: AsyncConnection, table: str) -> int:
    return int(await conn.scalar(text(f"select count(*) from {table}")) or 0)


async def _latest(conn: AsyncConnection, device_id: uuid.UUID) -> dict[str, Any]:
    result = await conn.execute(
        text(
            "select channel_key, ts, val_num, val_bool, val_str from telemetry_latest "
            "where device_id = :d"
        ),
        {"d": device_id},
    )
    return {r.channel_key: r for r in result}


ZERO_EVENTS = {"inserted": 0, "ignored": 0, "dropped": 0}


def _dropped(reason: str) -> dict[str, Any]:
    return {
        "result": "dropped",
        "reason": reason,
        "accepted": 0,
        "duplicates": 0,
        "dropped": [],
        "events": ZERO_EVENTS,
    }


async def _soft_delete(model: Any, row_id: uuid.UUID) -> None:
    async with system_session() as s:
        await s.execute(
            update(model).where(model.id == row_id).values(deleted_at=datetime.now(UTC))
        )


async def test_coldroom_payload_stored(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    device = await _device(world)
    received_at = _received_at()
    r = await push(
        client,
        envelope(
            world.gateway.id, "dev-1", COLDROOM, received_at=received_at, rssi="-71", snr="7.5"
        ),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {
        "result": "stored",
        "reason": None,
        "accepted": 3,
        "duplicates": 0,
        "dropped": [],
        "events": ZERO_EVENTS,
    }
    latest = await _latest(owner_conn, device.id)
    assert latest["air.temperature"].val_num == -18.5
    assert latest["air.humidity"].val_num == pytest.approx(62.3)
    assert latest["door.open"].val_bool is True
    assert {row.ts for row in latest.values()} == {received_at}

    [reception] = await _receptions(owner_conn)
    assert reception["tenant_id"] == world.tenant.id
    assert reception["gateway_id"] == world.gateway.id
    assert reception["device_id"] == device.id
    assert reception["external_id"] == "dev-1"
    assert reception["message_id"] == "m-1"
    assert reception["received_at"] == received_at
    assert reception["outcome"] == "stored"
    assert reception["reason"] is None
    assert reception["accepted"] == 3
    assert reception["duplicates"] == 0
    assert reception["dropped_readings"] == {}
    assert reception["rssi"] == -71
    assert reception["snr"] == pytest.approx(7.5)
    assert reception["payload_size"] == 6
    assert reception["payload_sha256"] == hashlib.sha256(COLDROOM).digest()


async def test_urlsafe_base64_and_unparseable_radio_values(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    await _device(world)
    # Chosen so its URL-safe encoding uses a character standard base64 does not have.
    payload = b'{"readings": {"air.humidity": 40}, "note": "?>>"}'
    assert set(base64.urlsafe_b64encode(payload)) & set(b"-_")
    r = await push(
        client,
        envelope(world.gateway.id, "dev-1", payload, urlsafe=True, rssi="99999", snr="nan"),
    )
    assert r.json()["result"] == "stored", r.text
    [reception] = await _receptions(owner_conn)
    assert reception["rssi"] is None
    assert reception["snr"] is None


async def test_passthrough_single_sample_uses_received_at(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    device = await _device(world)
    received_at = _received_at()
    payload = json.dumps({"readings": {"air.temperature": 4.5}}).encode()
    r = await push(client, envelope(world.gateway.id, "dev-1", payload, received_at=received_at))
    assert r.json()["result"] == "stored", r.text
    assert r.json()["accepted"] == 1
    latest = await _latest(owner_conn, device.id)
    assert latest["air.temperature"].ts == received_at
    assert latest["air.temperature"].val_num == 4.5


async def test_redelivery_is_duplicate(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    await _device(world)
    body = envelope(world.gateway.id, "dev-1", COLDROOM)
    first = await push(client, body)
    assert first.json()["result"] == "stored"
    telemetry = await _count(owner_conn, "telemetry")
    latest = await _count(owner_conn, "telemetry_latest")

    second = await push(client, body)
    assert second.status_code == 200
    assert second.json() == {
        "result": "duplicate",
        "reason": None,
        "accepted": 0,
        "duplicates": 0,
        "dropped": [],
        "events": ZERO_EVENTS,
    }
    assert len(await _receptions(owner_conn)) == 1
    assert await _count(owner_conn, "telemetry") == telemetry == 3
    assert await _count(owner_conn, "telemetry_latest") == latest == 3


async def test_concurrent_redelivery_stores_once(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    await _device(world)
    body = envelope(world.gateway.id, "dev-1", COLDROOM)
    responses = await asyncio.wait_for(
        asyncio.gather(push(client, body), push(client, body)), TIMEOUT
    )
    assert [r.status_code for r in responses] == [200, 200]
    assert sorted(r.json()["result"] for r in responses) == ["duplicate", "stored"]
    assert len(await _receptions(owner_conn)) == 1
    assert await _count(owner_conn, "telemetry") == 3


async def test_device_of_other_gateway_dropped_unknown_device(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    other_gateway = await make_gateway(world.site, name="Gateway 2")
    device = await make_device(world.zone, world.device_type, "dev-1", gateway=other_gateway)
    r = await push(client, envelope(world.gateway.id, "dev-1", COLDROOM))
    assert r.status_code == 200
    assert r.json() == _dropped("unknown_device")
    assert await _latest(owner_conn, device.id) == {}
    assert await _count(owner_conn, "telemetry") == 0
    [reception] = await _receptions(owner_conn)
    assert reception["gateway_id"] == world.gateway.id
    assert reception["tenant_id"] == world.tenant.id
    assert reception["device_id"] is None
    assert reception["outcome"] == "dropped"
    assert reception["reason"] == "unknown_device"


async def test_external_id_only_in_other_tenant_dropped(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await _world("acme")
    borealis = await _world("borealis")
    await _device(borealis, "dev-1")
    r = await push(client, envelope(acme.gateway.id, "dev-1", COLDROOM))
    assert r.json() == _dropped("unknown_device")
    assert await _count(owner_conn, "telemetry") == 0
    [reception] = await _receptions(owner_conn)
    assert reception["tenant_id"] == acme.tenant.id
    assert reception["device_id"] is None


async def test_deleted_device_dropped_unknown_device(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    device = await _device(world)
    await _soft_delete(Device, device.id)
    r = await push(client, envelope(world.gateway.id, "dev-1", COLDROOM))
    assert r.json() == _dropped("unknown_device")
    assert await _count(owner_conn, "telemetry") == 0


@pytest.mark.parametrize("case", ["unknown", "deleted-gateway", "deleted-site", "deleted-tenant"])
async def test_unknown_or_deleted_gateway_dropped_without_reception(
    client: httpx.AsyncClient, owner_conn: AsyncConnection, case: str
) -> None:
    world = await _world()
    await _device(world)
    gateway_id = world.gateway.id
    if case == "unknown":
        gateway_id = uuid.uuid4()
    elif case == "deleted-gateway":
        await _soft_delete(Gateway, world.gateway.id)
    elif case == "deleted-site":
        await _soft_delete(Site, world.site.id)
    else:
        await _soft_delete(Tenant, world.tenant.id)
    r = await push(client, envelope(gateway_id, "dev-1", COLDROOM))
    assert r.status_code == 200
    assert r.json() == _dropped("unknown_gateway")
    assert await _receptions(owner_conn) == []
    assert await _count(owner_conn, "telemetry") == 0


async def test_vendor_api_gateway_dropped(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    vendor = await make_gateway(world.site, name="Vendor", kind="vendor_cloud")
    await make_device(world.zone, world.device_type, "dev-1", gateway=vendor)
    r = await push(client, envelope(vendor.id, "dev-1", COLDROOM))
    assert r.json() == _dropped("unknown_gateway")
    assert await _receptions(owner_conn) == []
    assert await _count(owner_conn, "telemetry") == 0


def _without(body: dict[str, Any], *path: str) -> dict[str, Any]:
    target = body
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return body


def _with(body: dict[str, Any], value: Any, *path: str) -> dict[str, Any]:
    target = body
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return body


GW = "6f1c2c8e-0d6b-4c55-9b55-2a3f1d1e0a01"


def _malformed_cases() -> list[Any]:
    now = datetime.now(UTC)

    def base() -> dict[str, Any]:
        return envelope(GW, "dev-1", COLDROOM)

    return [
        pytest.param(b"not json", id="non-json"),
        pytest.param(b"\xff\xfe{", id="non-utf8"),
        pytest.param(b"[]", id="json-array"),
        pytest.param(_without(base(), "message"), id="missing-message"),
        pytest.param(_with(base(), "!!!not base64!!!", "message", "data"), id="bad-base64"),
        pytest.param(_with(base(), 12, "message", "data"), id="data-not-string"),
        pytest.param(_without(base(), "message", "messageId"), id="missing-message-id"),
        pytest.param(_with(base(), "", "message", "messageId"), id="empty-message-id"),
        pytest.param(_with(base(), "m" * 129, "message", "messageId"), id="long-message-id"),
        pytest.param(_without(base(), "message", "attributes"), id="missing-attributes"),
        pytest.param(
            _without(base(), "message", "attributes", "gatewayId"), id="missing-gateway-id"
        ),
        pytest.param(
            _with(base(), "gw-1", "message", "attributes", "gatewayId"), id="gateway-id-not-uuid"
        ),
        pytest.param(
            _without(base(), "message", "attributes", "externalId"), id="missing-external-id"
        ),
        pytest.param(
            _with(base(), "has space", "message", "attributes", "externalId"),
            id="bad-external-id",
        ),
        pytest.param(
            _without(base(), "message", "attributes", "receivedAt"), id="missing-received-at"
        ),
        pytest.param(
            _with(base(), "2026-11-19T10:00:00", "message", "attributes", "receivedAt"),
            id="naive-received-at",
        ),
        pytest.param(
            _with(base(), "yesterday", "message", "attributes", "receivedAt"),
            id="unparseable-received-at",
        ),
        pytest.param(
            _with(
                base(),
                (now + timedelta(hours=2)).isoformat(),
                "message",
                "attributes",
                "receivedAt",
            ),
            id="received-at-in-future",
        ),
        pytest.param(
            _with(
                base(),
                (now - timedelta(days=91)).isoformat(),
                "message",
                "attributes",
                "receivedAt",
            ),
            id="received-at-too-old",
        ),
    ]


@pytest.mark.parametrize("body", _malformed_cases())
async def test_malformed(
    client: httpx.AsyncClient, owner_conn: AsyncConnection, body: dict[str, Any] | bytes
) -> None:
    # The envelope names a real gateway, so a lenient parser would get as far as a reception.
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    async with system_session() as s:
        s.add(
            Gateway(
                id=uuid.UUID(GW),
                tenant_id=tenant.id,
                site_id=site.id,
                kind="physical",
                transport="broker",
                name="Gateway 1",
            )
        )
    r = await push(client, body)
    assert r.status_code == 200, r.text
    assert r.json() == _dropped("malformed_envelope")
    assert await _receptions(owner_conn) == []


GARBAGE = [
    pytest.param("coldroom_v1", b"", id="coldroom-empty"),
    pytest.param("coldroom_v1", bytes.fromhex("010108FC02"), id="coldroom-truncated"),
    pytest.param("coldroom_v1", bytes.fromhex("010108FC026C00"), id="coldroom-overlong"),
    pytest.param("coldroom_v1", bytes.fromhex("020108FC026C"), id="coldroom-unknown-version"),
    pytest.param("passthrough", b"", id="passthrough-empty"),
    pytest.param("passthrough", b"\xff\xfe\xfd secret", id="passthrough-invalid-utf8"),
    pytest.param("passthrough", b'["secret-array"]', id="passthrough-json-array"),
    pytest.param("passthrough", b'{"secret": 1}', id="passthrough-no-readings"),
    pytest.param(
        "passthrough",
        b'{"readings": {"\\ud800": 1, "air.humidity": 40}}',
        id="passthrough-lone-surrogate-key",
    ),
    pytest.param(
        "passthrough",
        b'{"readings": {"a\\u0000b": 1, "air.humidity": 40}}',
        id="passthrough-nul-key",
    ),
]


@pytest.mark.parametrize(("decoder", "payload"), GARBAGE)
async def test_garbage_payloads_dropped_decode_error(
    client: httpx.AsyncClient, owner_conn: AsyncConnection, decoder: str, payload: bytes
) -> None:
    world = await _world(decoder=decoder)
    device = await _device(world)
    r = await push(client, envelope(world.gateway.id, "dev-1", payload))
    assert r.status_code == 200, r.text
    assert r.json() == _dropped("decode_error")
    assert await _count(owner_conn, "telemetry") == 0
    [reception] = await _receptions(owner_conn)
    assert reception["outcome"] == "dropped"
    assert reception["reason"] == "decode_error"
    assert reception["device_id"] == device.id
    assert reception["payload_size"] == len(payload)
    detail = reception["detail"]
    assert detail
    assert len(detail) <= 200
    assert "secret" not in detail
    if payload:
        assert payload.hex() not in detail.lower()
        assert payload.decode("latin-1") not in detail


async def test_oversized_payload_dropped(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    device = await _device(world)
    big = b"x" * (70 * 1024)
    r = await push(client, envelope(world.gateway.id, "dev-1", big, message_id="big"))
    assert r.status_code == 200
    assert r.json() == _dropped("payload_too_large")

    at_limit = b" " * (65_536 - 2) + b"{}"
    r = await push(client, envelope(world.gateway.id, "dev-1", at_limit, message_id="limit"))
    assert r.json() == _dropped("decode_error")  # within the limit, so it reaches the decoder

    rows = {row["message_id"]: row for row in await _receptions(owner_conn)}
    assert rows["big"]["reason"] == "payload_too_large"
    assert rows["big"]["payload_size"] == 70 * 1024
    assert rows["big"]["payload_sha256"] == hashlib.sha256(big).digest()
    assert rows["big"]["device_id"] == device.id
    assert rows["big"]["detail"] is None
    assert rows["limit"]["reason"] == "decode_error"


async def test_unknown_channel_and_invalid_value_counted(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world(decoder="passthrough")
    device = await _device(world)
    # NaN is valid to Python's JSON reader; the ingest service refuses it as a number.
    payload = b'{"readings": {"air.temperature": NaN, "bogus": 1, "air.humidity": 40}}'
    r = await push(client, envelope(world.gateway.id, "dev-1", payload))
    assert r.status_code == 200
    body = r.json()
    assert body["result"] == "stored"
    assert body["accepted"] == 1
    assert sorted((d["key"], d["reason"]) for d in body["dropped"]) == [
        ("air.temperature", "invalid_value"),
        ("bogus", "unknown_channel"),
    ]
    assert set(await _latest(owner_conn, device.id)) == {"air.humidity"}
    [reception] = await _receptions(owner_conn)
    assert reception["outcome"] == "stored"
    assert reception["accepted"] == 1
    assert reception["dropped_readings"] == {"unknown_channel": 1, "invalid_value": 1}


async def test_transient_failure_is_5xx_and_writes_nothing(
    client: httpx.AsyncClient, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await _world()
    await _device(world)
    body = envelope(world.gateway.id, "dev-1", COLDROOM)

    async def failing_insert(
        db: AsyncSession, *, tenant_id: uuid.UUID, reception: Reception
    ) -> bool:
        await db.execute(text("select 1 / 0"))  # a real database error, after ingest
        return True

    monkeypatch.setattr(routes_push, "record_reception", failing_insert)
    r = await push(client, body)
    assert r.status_code == 500
    assert await _count(owner_conn, "telemetry") == 0
    assert await _count(owner_conn, "telemetry_latest") == 0
    assert await _receptions(owner_conn) == []

    monkeypatch.undo()
    retry = await push(client, body)
    assert retry.json()["result"] == "stored"
    assert retry.json()["accepted"] == 3
    assert await _count(owner_conn, "telemetry") == 3
    assert len(await _receptions(owner_conn)) == 1


async def test_partition_busy_is_503(
    client: httpx.AsyncClient,
    owner_engine: AsyncEngine,
    owner_conn: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _world()
    await _device(world)
    received_at = _received_at() - timedelta(days=60)
    month = partitions.month_of(received_at.date())
    name = f"receptions_y{month:%Y}m{month:%m}"
    assert month != date.today().replace(day=1)
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT_MS", 300)
    await owner_conn.execute(text(f"drop table if exists {name}"))
    async with owner_engine.connect() as holder:
        await holder.execute(text("begin"))
        await holder.execute(text("lock table receptions in access share mode"))
        try:
            r = await asyncio.wait_for(
                push(
                    client, envelope(world.gateway.id, "dev-1", COLDROOM, received_at=received_at)
                ),
                TIMEOUT,
            )
        finally:
            await holder.execute(text("rollback"))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "telemetry_busy"
    assert await _count(owner_conn, "telemetry") == 0
    assert await _receptions(owner_conn) == []


async def test_push_requires_forwarder_secret(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    world = await _world()
    await _device(world)
    body = envelope(world.gateway.id, "dev-1", COLDROOM)
    missing = await client.post(PUSH, json=body)
    broker = await client.post(
        PUSH, json=body, headers={"Authorization": f"Bearer {TEST_BROKER_AUTH_SECRET}"}
    )
    for r in (missing, broker):
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthenticated"
    assert await _receptions(owner_conn) == []
    assert await _count(owner_conn, "telemetry") == 0


async def test_push_is_not_in_openapi(client: httpx.AsyncClient) -> None:
    paths = (await client.get("/api/v1/openapi.json")).json()["paths"]
    assert not any(path.startswith("/internal") for path in paths)


async def test_missing_reception_partition_is_created_before_the_transaction(
    client: httpx.AsyncClient, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The duplicate check reads `receptions`; if the month's partition were only ensured
    afterwards, the request's own lock on the parent would block its creation (503)."""
    world = await _world()
    await _device(world)
    received_at = _received_at() - timedelta(days=45)
    month = partitions.month_of(received_at.date())
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT_MS", 300)
    await owner_conn.execute(text(f"drop table if exists receptions_y{month:%Y}m{month:%m}"))
    r = await push(client, envelope(world.gateway.id, "dev-1", COLDROOM, received_at=received_at))
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "stored"
    assert len(await _receptions(owner_conn)) == 1
