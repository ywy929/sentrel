"""``GET /gateways/{id}/receptions``: the reception log, newest first."""

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx
import pytest

from sentrel.db.session import tenant_session
from sentrel.devices.models import Gateway
from sentrel.telemetry.receptions import Reception, record_reception
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_gateway, make_site, make_tenant, make_user

API = "/api/v1"


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _q(ts: datetime) -> str:
    return quote(ts.isoformat(), safe="")


async def _setup(slug: str = "acme") -> tuple[Tenant, Gateway, dict[str, str]]:
    tenant = await make_tenant(slug)
    gateway = await make_gateway(await make_site(tenant))
    viewer = await make_user(f"viewer@{slug}.example", tenant=tenant, role="viewer")
    return tenant, gateway, auth_headers(viewer, tenant)


async def _record(tenant: Tenant, gateway: Gateway, received_at: datetime, **kw: object) -> None:
    values: dict[str, object] = {
        "gateway_id": gateway.id,
        "received_at": received_at,
        "message_id": "m-1",
        "device_id": None,
        "external_id": "dev-1",
        "payload_sha256": hashlib.sha256(b"x").digest(),
        "payload_size": 1,
        "outcome": "stored",
    }
    values.update(kw)
    async with tenant_session(tenant.id) as db:
        await record_reception(db, tenant_id=tenant.id, reception=Reception(**values))  # type: ignore[arg-type]


def _url(gateway_id: uuid.UUID, query: str = "") -> str:
    return f"{API}/gateways/{gateway_id}/receptions{query}"


async def test_receptions_newest_first_with_cursor_paging(client: httpx.AsyncClient) -> None:
    tenant, gateway, headers = await _setup()
    base = _now() - timedelta(hours=1)
    # Two share a timestamp, so the message id breaks the tie.
    stamps = [base, base + timedelta(seconds=1), base + timedelta(seconds=1), base]
    for i, ts in enumerate(stamps):
        await _record(tenant, gateway, ts, message_id=f"m-{i}")
    expected = ["m-2", "m-1", "m-3", "m-0"]

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        query = "?limit=2" + (f"&cursor={cursor}" if cursor else "")
        body = (await client.get(_url(gateway.id, query), headers=headers)).json()
        pages += 1
        seen += [item["messageId"] for item in body["items"]]
        cursor = body["nextCursor"]
        if cursor is None:
            break
    assert seen == expected
    assert pages == 2  # the last page holds exactly `limit` items and ends the paging

    first = (await client.get(_url(gateway.id, "?limit=1"), headers=headers)).json()["items"][0]
    assert set(first) == {
        "receivedAt",
        "messageId",
        "deviceId",
        "externalId",
        "payloadSha256",
        "payloadSize",
        "rssi",
        "snr",
        "outcome",
        "reason",
        "detail",
        "accepted",
        "duplicates",
        "droppedReadings",
        "eventsInserted",
        "eventsIgnored",
        "eventsDropped",
    }
    assert first["payloadSha256"] == hashlib.sha256(b"x").hexdigest()


async def test_receptions_filters_device_and_outcome(client: httpx.AsyncClient) -> None:
    tenant, gateway, headers = await _setup()
    device_id = uuid.uuid4()
    now = _now() - timedelta(minutes=5)
    await _record(tenant, gateway, now, message_id="a", device_id=device_id)
    await _record(tenant, gateway, now, message_id="b", outcome="dropped", reason="unknown_device")
    by_device = (
        await client.get(_url(gateway.id, f"?deviceId={device_id}"), headers=headers)
    ).json()
    assert [i["messageId"] for i in by_device["items"]] == ["a"]
    dropped = (await client.get(_url(gateway.id, "?outcome=dropped"), headers=headers)).json()
    assert [i["messageId"] for i in dropped["items"]] == ["b"]
    assert dropped["items"][0]["reason"] == "unknown_device"
    bad = await client.get(_url(gateway.id, "?outcome=bogus"), headers=headers)
    assert bad.status_code == 422


async def test_receptions_range_cap(client: httpx.AsyncClient) -> None:
    _, gateway, headers = await _setup()
    to = _now()
    ok = await client.get(
        _url(gateway.id, f"?from={_q(to - timedelta(days=31))}&to={_q(to)}"), headers=headers
    )
    assert ok.status_code == 200
    too_big = await client.get(
        _url(gateway.id, f"?from={_q(to - timedelta(days=31, seconds=1))}&to={_q(to)}"),
        headers=headers,
    )
    assert too_big.status_code == 400
    assert too_big.json()["error"]["code"] == "range_too_large"
    naive = await client.get(_url(gateway.id, "?from=2026-01-01T00:00:00"), headers=headers)
    assert naive.status_code == 422


async def test_receptions_invalid_cursor_400(client: httpx.AsyncClient) -> None:
    _, gateway, headers = await _setup()
    naive = base64.urlsafe_b64encode(b'["2026-01-01T00:00:00", "m"]').decode()
    wrong_shape = base64.urlsafe_b64encode(b'["2026-01-01T00:00:00+00:00"]').decode()
    for cursor in ("!!!", base64.urlsafe_b64encode(b"nope").decode(), naive, wrong_shape):
        response = await client.get(_url(gateway.id, f"?cursor={cursor}"), headers=headers)
        assert response.status_code == 400, cursor
        assert response.json()["error"]["code"] == "invalid_cursor"


async def test_other_tenant_gateway_404(client: httpx.AsyncClient) -> None:
    _, gateway, _ = await _setup("acme")
    _, _, headers_b = await _setup("borealis")
    assert (await client.get(_url(gateway.id), headers=headers_b)).status_code == 404
    assert (await client.get(_url(uuid.uuid4()), headers=headers_b)).status_code == 404


async def test_viewer_can_read(client: httpx.AsyncClient) -> None:
    tenant, gateway, headers = await _setup()
    await _record(tenant, gateway, _now() - timedelta(minutes=1))
    response = await client.get(_url(gateway.id), headers=headers)
    assert response.status_code == 200
    assert len(response.json()["items"]) == 1


def _cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode()


async def test_receptions_malformed_cursors_are_400_not_500(client: httpx.AsyncClient) -> None:
    _, gateway, headers = await _setup()
    ts = "2026-01-01T00:00:00+00:00"
    cursors = {
        "deeply-nested": _cursor("[" * 3000),
        "nul-message-id": _cursor(json.dumps([ts, "a\x00b"])),
        "lone-surrogate-message-id": _cursor(r'["' + ts + r'", "\ud800"]'),
        "empty-message-id": _cursor(json.dumps([ts, ""])),
        "overlong-message-id": _cursor(json.dumps([ts, "m" * 129])),
    }
    for name, cursor in cursors.items():
        response = await client.get(_url(gateway.id, f"?cursor={cursor}"), headers=headers)
        assert response.status_code == 400, name
        assert response.json()["error"]["code"] == "invalid_cursor", name


async def test_receptions_range_at_the_datetime_floor_is_400(client: httpx.AsyncClient) -> None:
    _, gateway, headers = await _setup()
    response = await client.get(
        _url(gateway.id, f"?to={_q(datetime(1, 1, 1, tzinfo=UTC))}"), headers=headers
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_range"


@pytest.mark.parametrize("name", ["from", "to"])
@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
async def test_extreme_range_bounds_are_400(
    client: httpx.AsyncClient, name: str, value: str
) -> None:
    _, gateway, headers = await _setup()
    r = await client.get(_url(gateway.id, f"?{name}={quote(value, safe='')}"), headers=headers)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_range"
