"""REST ingest: POST /devices/{id}/telemetry for service principals."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.devices.models import Device
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

DEVICES = "/api/v1/devices"
ME = "/api/v1/auth/me"
SP = "/api/v1/service-principals"
WRITE = ("telemetry:write",)


def _ts(**delta: float) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def _setup(slug: str = "acme") -> tuple[Tenant, Device, dict[str, str]]:
    tenant = await make_tenant(slug)
    zone = await make_zone(await make_site(tenant))
    device = await make_device(zone, await make_device_type(tenant))
    _, key = await make_service_key(tenant, scopes=WRITE)
    return tenant, device, _bearer(key)


def _url(device: Device) -> str:
    return f"{DEVICES}/{device.id}/telemetry"


async def test_service_key_posts_and_gets_counts(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    body = {
        "samples": [
            {"ts": _ts(minutes=5), "readings": {"air.temperature": 4.5, "door.open": False}},
            {"ts": _ts(minutes=4), "readings": {"air.temperature": 4.7}},
        ]
    }
    r = await client.post(_url(device), json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 3, "duplicates": 0, "dropped": []}
    again = await client.post(_url(device), json=body, headers=headers)
    assert again.json() == {"accepted": 0, "duplicates": 3, "dropped": []}


async def test_response_lists_dropped_keys_with_reasons(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    ts = _ts(minutes=1)
    body = {
        "samples": [
            {"ts": ts, "readings": {"air.temperature": 1, "nope": 2, "door.open": "maybe"}},
            {"ts": _ts(days=200), "readings": {"air.temperature": 1}},
        ]
    }
    r = await client.post(_url(device), json=body, headers=headers)
    assert r.status_code == 200
    data = r.json()
    assert data["accepted"] == 1
    reasons = {(d["key"], d["reason"]) for d in data["dropped"]}
    assert reasons == {
        ("nope", "unknown_channel"),
        ("door.open", "invalid_value"),
        (None, "stale_timestamp"),
    }
    assert all("ts" in d for d in data["dropped"])


async def test_all_dropped_is_still_200_with_zero_accepted(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    body = {"samples": [{"ts": _ts(minutes=1), "readings": {"nope": 1}}]}
    r = await client.post(_url(device), json=body, headers=headers)
    assert r.status_code == 200
    assert r.json()["accepted"] == 0
    assert r.json()["dropped"][0]["reason"] == "unknown_channel"


async def test_user_tokens_cannot_ingest_403(client: httpx.AsyncClient) -> None:
    tenant, device, _ = await _setup()
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    body = {"samples": [{"ts": _ts(minutes=1), "readings": {"air.temperature": 1}}]}
    r = await client.post(_url(device), json=body, headers=auth_headers(admin, tenant))
    assert r.status_code == 403


async def test_read_only_service_key_is_403(client: httpx.AsyncClient) -> None:
    tenant, device, _ = await _setup()
    _, key = await make_service_key(tenant, scopes=("telemetry:read",), name="reader")
    body = {"samples": [{"ts": _ts(minutes=1), "readings": {"air.temperature": 1}}]}
    r = await client.post(_url(device), json=body, headers=_bearer(key))
    assert r.status_code == 403


async def test_unknown_deleted_and_other_tenants_device_are_404_and_store_nothing(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    _, device, headers = await _setup("acme")
    _, other, _ = await _setup("borealis")
    await owner_conn.execute(
        text("update devices set deleted_at = now() where id = :i"), {"i": device.id}
    )
    await owner_conn.commit()
    body = {"samples": [{"ts": _ts(minutes=1), "readings": {"air.temperature": 1}}]}
    for target in (device.id, other.id, uuid.uuid4()):
        r = await client.post(f"{DEVICES}/{target}/telemetry", json=body, headers=headers)
        assert r.status_code == 404, target
        assert r.json()["error"]["code"] == "not_found"
    count = (await owner_conn.execute(text("select count(*) from telemetry"))).scalar_one()
    assert count == 0


async def test_naive_ts_is_422(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    naive = datetime.now(UTC).replace(tzinfo=None).isoformat()
    body = {"samples": [{"ts": naive, "readings": {"air.temperature": 1}}]}
    r = await client.post(_url(device), json=body, headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


async def test_limits_are_422(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    ts = _ts(minutes=1)

    def sample(n: int) -> dict[str, Any]:
        return {"ts": ts, "readings": {f"k{i}": 1 for i in range(n)}}

    cases = {
        "no samples": {"samples": []},
        "101 samples": {"samples": [sample(1)] * 101},
        "101 readings": {"samples": [sample(101)]},
        "1001 total": {"samples": [sample(100)] * 10 + [sample(1)]},
        "empty readings": {"samples": [{"ts": ts, "readings": {}}]},
    }
    for name, body in cases.items():
        r = await client.post(_url(device), json=body, headers=headers)
        assert r.status_code == 422, name
        assert r.json()["error"]["code"] == "validation_error", name
    at_limit = {"samples": [sample(100)] * 10}
    assert (await client.post(_url(device), json=at_limit, headers=headers)).status_code == 200


async def test_non_object_readings_is_422(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    for readings in ([], "x", 5, None):
        body = {"samples": [{"ts": _ts(minutes=1), "readings": readings}]}
        r = await client.post(_url(device), json=body, headers=headers)
        assert r.status_code == 422, readings


async def test_1e309_in_body_is_dropped_invalid_value_not_500(client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    raw = (
        '{"samples": [{"ts": ' + json.dumps(_ts(minutes=1)) + ', "readings": '
        '{"air.temperature": 1e309, "air.humidity": 40}}]}'
    )
    r = await client.post(
        _url(device), content=raw, headers={**headers, "Content-Type": "application/json"}
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["accepted"] == 1
    assert [(d["key"], d["reason"]) for d in data["dropped"]] == [
        ("air.temperature", "invalid_value")
    ]


async def test_scopes_in_me_and_service_key_creation(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    headers = auth_headers(admin, tenant)
    assert "telemetry:read" in (await client.get(ME, headers=headers)).json()["scopes"]
    viewer = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    scopes = (await client.get(ME, headers=auth_headers(viewer, tenant))).json()["scopes"]
    assert scopes == ["alarms:read", "hierarchy:read", "telemetry:read"]
    r = await client.post(
        SP,
        json={"name": "feeder", "scopes": ["telemetry:write", "telemetry:read"]},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["scopes"] == ["telemetry:read", "telemetry:write"]


async def test_reading_key_longer_than_any_channel_key_is_422(client: httpx.AsyncClient) -> None:
    """Unknown keys are echoed back under dropped, so their length is bounded at 65, the
    longest a channel key can be (two 32-character segments and a dot)."""
    _, device, headers = await _setup()
    longest = "a" * 32 + "." + "b" * 32
    ok = {"samples": [{"ts": _ts(minutes=1), "readings": {longest: 1}}]}
    r = await client.post(_url(device), json=ok, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["dropped"][0]["key"] == longest
    huge = "k" * 10_000
    too_long = {"samples": [{"ts": _ts(minutes=1), "readings": {longest + "c": 1, huge: 2}}]}
    r = await client.post(_url(device), json=too_long, headers=headers)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "validation_error"
    assert longest not in r.text and huge not in r.text  # the 422 does not echo them either


async def test_reading_keys_that_cannot_be_echoed_are_422(client: httpx.AsyncClient) -> None:
    """A lone surrogate or a NUL cannot be rendered back (or stored), so the body is refused."""
    _, device, headers = await _setup()
    for key in ("\ud800", "a\x00b"):
        body = {"samples": [{"ts": _ts(minutes=1), "readings": {key: 1, "air.humidity": 40}}]}
        r = await client.post(
            _url(device),
            content=json.dumps(body),  # ensure_ascii escapes the surrogate
            headers={**headers, "Content-Type": "application/json"},
        )
        assert r.status_code == 422, (key, r.text)
        assert r.json()["error"]["code"] == "validation_error"
