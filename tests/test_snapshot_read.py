"""Snapshot reads: latest per device, a named event, short-lived URLs, failing closed."""

import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.blobs.keys import tenant_prefix
from sentrel.blobs.local import LocalStore, _unb64
from sentrel.devices.models import Device
from sentrel.tenancy.models import Tenant
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_zone,
)

BASE = "http://blobs.test"
JPEG = "image/jpeg"
API = "/api/v1"


@pytest.fixture
def store(app: ASGIApp, tmp_path: Path) -> LocalStore:
    local = LocalStore(tmp_path / "blobs", "test-blob-secret-0123456789-abcdefghij", BASE)
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    inner.state.blob_store = local
    return local


@pytest.fixture
async def blobs_client(app: ASGIApp, store: LocalStore) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _setup(slug: str = "acme") -> tuple[Tenant, Device, dict[str, str]]:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    device = await make_device(await make_zone(site), await make_device_type(tenant))
    _, key = await make_service_key(
        tenant, scopes=("blobs:write", "events:write", "telemetry:read"), name=f"key-{slug}"
    )
    return tenant, device, {"Authorization": f"Bearer {key}"}


async def _upload_snapshot(
    c: httpx.AsyncClient, device: Device, headers: dict[str, str], data: bytes, ts: datetime
) -> str:
    """Mint, upload and push a snapshot event; return its key."""
    r = await c.post(
        f"{API}/devices/{device.id}/uploads", json={"contentType": JPEG}, headers=headers
    )
    assert r.status_code == 201, r.text
    minted = r.json()
    put = await c.put(
        minted["upload"]["url"].removeprefix(BASE), content=data, headers={"Content-Type": JPEG}
    )
    assert put.status_code == 201
    body = {"key": minted["key"], "contentType": JPEG, "size": len(data)}
    pushed = await c.post(
        f"{API}/devices/{device.id}/events",
        json={"events": [{"type": "snapshot", "ts": ts.isoformat(), "body": body}]},
        headers=headers,
    )
    assert pushed.status_code == 200, pushed.text
    return str(minted["key"])


async def test_latest_snapshot_signed_url_downloads_on_local(
    blobs_client: httpx.AsyncClient,
) -> None:
    _, device, headers = await _setup()
    now = datetime.now(UTC)
    await _upload_snapshot(blobs_client, device, headers, b"old", now - timedelta(minutes=5))
    key = await _upload_snapshot(
        blobs_client, device, headers, b"new-bytes", now - timedelta(minutes=1)
    )
    r = await blobs_client.get(f"{API}/devices/{device.id}/snapshot", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["key"] == key
    assert body["contentType"] == JPEG
    assert body["size"] == len(b"new-bytes")
    assert datetime.fromisoformat(body["ts"]) == (now - timedelta(minutes=1))
    assert datetime.fromisoformat(body["expiresAt"]) > datetime.now(UTC)
    got = await blobs_client.get(body["url"].removeprefix(BASE))
    assert got.status_code == 200
    assert got.content == b"new-bytes"


async def test_named_event_blob(blobs_client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    now = datetime.now(UTC)
    key = await _upload_snapshot(blobs_client, device, headers, b"one", now - timedelta(minutes=5))
    await _upload_snapshot(blobs_client, device, headers, b"two", now - timedelta(minutes=1))
    listed = await blobs_client.get(f"{API}/events?type=snapshot", headers=headers)
    event = next(e for e in listed.json()["items"] if e["body"]["key"] == key)
    r = await blobs_client.get(f"{API}/events/{event['id']}/blob", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["eventId"] == event["id"]
    assert r.json()["key"] == key
    got = await blobs_client.get(r.json()["url"].removeprefix(BASE))
    assert got.content == b"one"


async def test_non_snapshot_event_404(blobs_client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    await blobs_client.post(
        f"{API}/devices/{device.id}/events",
        json={"events": [{"type": "door", "ts": datetime.now(UTC).isoformat(), "body": {"n": 1}}]},
        headers=headers,
    )
    event = (await blobs_client.get(f"{API}/events", headers=headers)).json()["items"][0]
    r = await blobs_client.get(f"{API}/events/{event['id']}/blob", headers=headers)
    assert r.status_code == 404


async def test_no_snapshot_404(blobs_client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    r = await blobs_client.get(f"{API}/devices/{device.id}/snapshot", headers=headers)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "no_snapshot"


async def _insert_event(
    owner_conn: AsyncConnection, tenant: Tenant, device: Device, body: Any
) -> uuid.UUID:
    """Insert a snapshot row directly, bypassing ingest validation."""
    event_id = uuid.uuid4()
    await owner_conn.execute(
        text(
            "insert into events"
            " (id, tenant_id, device_id, site_id, type, ts, body, source, received_at)"
            " select :id, :tid, d.id, z.site_id, 'snapshot', now(), cast(:body as jsonb),"
            " 'rest', now()"
            " from devices d join zones z on z.id = d.zone_id where d.id = :did"
        ),
        {"id": event_id, "tid": tenant.id, "did": device.id, "body": json.dumps(body)},
    )
    await owner_conn.commit()
    return event_id


async def test_foreign_key_in_stored_row_404_never_signed(
    blobs_client: httpx.AsyncClient,
    owner_conn: AsyncConnection,
    store: LocalStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant, device, headers = await _setup()
    other = uuid.uuid4()
    bad_keys = [
        f"{tenant_prefix(other)}d/{device.id}/x.jpg",
        f"{tenant_prefix(tenant.id)}../{other}/secret-raw-key.jpg",
    ]
    calls: list[str] = []
    monkeypatch.setattr(store, "sign_download", lambda *a, **k: calls.append("signed") or "x")
    for bad in bad_keys:
        event_id = await _insert_event(owner_conn, tenant, device, {"key": bad})
        with caplog.at_level(logging.WARNING, logger="sentrel.blobs"):
            r = await blobs_client.get(f"{API}/events/{event_id}/blob", headers=headers)
        assert r.status_code == 404
        await owner_conn.execute(text("delete from events where id = :id"), {"id": event_id})
        await owner_conn.commit()
    r = await blobs_client.get(f"{API}/devices/{device.id}/snapshot", headers=headers)
    assert r.status_code == 404  # no snapshot left
    assert calls == []
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)
    assert "secret-raw-key" not in caplog.text
    assert str(other) not in caplog.text


async def test_cross_tenant_404(blobs_client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup("acme")
    await _upload_snapshot(
        blobs_client, device, headers, b"x", datetime.now(UTC) - timedelta(minutes=1)
    )
    event = (await blobs_client.get(f"{API}/events", headers=headers)).json()["items"][0]
    _, _, other = await _setup("globex")
    r = await blobs_client.get(f"{API}/events/{event['id']}/blob", headers=other)
    assert r.status_code == 404
    r = await blobs_client.get(f"{API}/devices/{device.id}/snapshot", headers=other)
    assert r.status_code == 404


async def test_read_url_expires_60s(blobs_client: httpx.AsyncClient) -> None:
    _, device, headers = await _setup()
    await _upload_snapshot(
        blobs_client, device, headers, b"x", datetime.now(UTC) - timedelta(minutes=1)
    )
    before = datetime.now(UTC)
    r = await blobs_client.get(f"{API}/devices/{device.id}/snapshot", headers=headers)
    body = r.json()
    token = body["url"].removeprefix(f"{BASE}/blobs/")
    claims = json.loads(_unb64(token.partition(".")[0]))
    assert claims["op"] == "get"
    assert before.timestamp() + 59 <= claims["exp"] <= datetime.now(UTC).timestamp() + 60
    assert abs((datetime.fromisoformat(body["expiresAt"]) - before).total_seconds() - 60) < 5


async def test_snapshot_requires_telemetry_read(blobs_client: httpx.AsyncClient) -> None:
    tenant, device, _ = await _setup()
    _, key = await make_service_key(tenant, scopes=("blobs:write",), name="nope")
    r = await blobs_client.get(
        f"{API}/devices/{device.id}/snapshot", headers={"Authorization": f"Bearer {key}"}
    )
    assert r.status_code == 403
