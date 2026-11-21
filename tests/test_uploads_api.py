"""Minting upload URLs: scope, device checks, type and size bounds, the per-device rate limit."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.blobs import ratelimit
from sentrel.blobs.local import LocalStore
from sentrel.db.session import tenant_session
from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site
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

BASE = "http://blobs.test"
JPEG = "image/jpeg"
MAX = 10485760


@pytest.fixture
def store(app: ASGIApp, tmp_path: Path) -> LocalStore:
    """The app's lifespan does not run under ASGITransport, so give it a store."""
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


async def _device(tenant: Tenant, external_id: str = "dev-1", site: Site | None = None) -> Device:
    site = site or await make_site(tenant)
    return await make_device(
        await make_zone(site, f"Zone {external_id}"),
        await make_device_type(tenant, name=f"Type {external_id}"),
        external_id=external_id,
    )


async def _key(tenant: Tenant) -> dict[str, str]:
    _, key = await make_service_key(tenant, scopes=("blobs:write",), name=f"cam-{tenant.slug}")
    return {"Authorization": f"Bearer {key}"}


def _url(device: Device) -> str:
    return f"/api/v1/devices/{device.id}/uploads"


async def _mint_rows(owner_conn: AsyncConnection) -> int:
    return (await owner_conn.execute(text("select count(*) from upload_mints"))).scalar_one()


async def test_mint_returns_key_in_device_prefix_and_upload_works_on_local(
    blobs_client: httpx.AsyncClient, store: LocalStore
) -> None:
    tenant = await make_tenant("acme")
    device = await _device(tenant)
    r = await blobs_client.post(
        _url(device), json={"contentType": JPEG}, headers=await _key(tenant)
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["key"].startswith(f"t/{tenant.id}/d/{device.id}/")
    assert body["key"].endswith(".jpg")
    assert body["maxBytes"] == MAX
    assert body["upload"]["method"] == "PUT"
    assert body["upload"]["headers"] == {"Content-Type": JPEG}
    assert body["upload"]["fields"] == {}
    assert datetime.fromisoformat(body["expiresAt"]) > datetime.now(UTC)

    path = body["upload"]["url"].removeprefix(BASE)
    put = await blobs_client.put(path, content=b"jpeg-bytes", headers=body["upload"]["headers"])
    assert put.status_code == 201
    assert (store.root / body["key"]).read_bytes() == b"jpeg-bytes"


async def test_mint_requires_service_scope_people_403(
    blobs_client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant = await make_tenant("acme")
    device = await _device(tenant)
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    r = await blobs_client.post(
        _url(device), json={"contentType": JPEG}, headers=auth_headers(admin, tenant)
    )
    assert r.status_code == 403
    _, other = await make_service_key(tenant, scopes=("hierarchy:read",), name="other")
    r = await blobs_client.post(
        _url(device), json={"contentType": JPEG}, headers={"Authorization": f"Bearer {other}"}
    )
    assert r.status_code == 403
    assert await _mint_rows(owner_conn) == 0


async def test_mint_unknown_type_415(
    blobs_client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant = await make_tenant("acme")
    device = await _device(tenant)
    r = await blobs_client.post(
        _url(device), json={"contentType": "text/html"}, headers=await _key(tenant)
    )
    assert r.status_code == 415
    assert r.json()["error"]["code"] == "unsupported_content_type"
    assert await _mint_rows(owner_conn) == 0  # a refused type does not use the budget


async def test_mint_size_tightens_cap(blobs_client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    device = await _device(tenant)
    headers = await _key(tenant)
    r = await blobs_client.post(
        _url(device), json={"contentType": JPEG, "size": 1000}, headers=headers
    )
    assert r.status_code == 201
    assert r.json()["maxBytes"] == 1000
    path = r.json()["upload"]["url"].removeprefix(BASE)
    big = await blobs_client.put(path, content=b"x" * 1001, headers={"Content-Type": JPEG})
    assert big.status_code == 413
    for size in (0, MAX + 1):
        bad = await blobs_client.post(
            _url(device), json={"contentType": JPEG, "size": size}, headers=headers
        )
        assert bad.status_code == 422, size


async def test_cross_tenant_device_404(blobs_client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    other = await make_tenant("borealis")
    theirs = await _device(other)
    r = await blobs_client.post(_url(theirs), json={"contentType": JPEG}, headers=await _key(acme))
    assert r.status_code == 404


async def test_rate_limit_eleventh_429_other_device_unaffected(
    blobs_client: httpx.AsyncClient,
) -> None:
    tenant = await make_tenant("acme")
    first = await _device(tenant, "dev-1")
    second = await _device(tenant, "dev-2", site=await make_site(tenant, slug="depot-south"))
    headers = await _key(tenant)
    for _ in range(10):
        ok = await blobs_client.post(_url(first), json={"contentType": JPEG}, headers=headers)
        assert ok.status_code == 201
    over = await blobs_client.post(_url(first), json={"contentType": JPEG}, headers=headers)
    assert over.status_code == 429
    assert over.json()["error"]["code"] == "rate_limited"
    assert 1 <= int(over.headers["Retry-After"]) <= 60
    fine = await blobs_client.post(_url(second), json={"contentType": JPEG}, headers=headers)
    assert fine.status_code == 201


async def test_unauthenticated_never_counts(
    blobs_client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant = await make_tenant("acme")
    device = await _device(tenant)
    for headers in ({}, {"Authorization": "Bearer sk_00000000_" + "0" * 43}):
        for _ in range(12):
            r = await blobs_client.post(_url(device), json={"contentType": JPEG}, headers=headers)
            assert r.status_code == 401
    assert await _mint_rows(owner_conn) == 0


async def test_take_counts_per_minute_and_prunes_old_rows(owner_conn: AsyncConnection) -> None:
    tenant = await make_tenant("acme")
    device = await _device(tenant)
    now = datetime(2026, 11, 21, 9, 0, 30, tzinfo=UTC)
    async with tenant_session(tenant.id) as db:
        assert await ratelimit.take(db, tenant.id, device.id, now - timedelta(hours=2)) is None
    async with tenant_session(tenant.id) as db:
        for _ in range(3):
            assert await ratelimit.take(db, tenant.id, device.id, now, limit=3) is None
        assert await ratelimit.take(db, tenant.id, device.id, now, limit=3) == 30
        # the next minute starts a fresh count
        assert (
            await ratelimit.take(db, tenant.id, device.id, now + timedelta(seconds=30), limit=3)
            is None
        )
    rows = (await owner_conn.execute(text("select minute from upload_mints"))).scalars().all()
    assert len(rows) == 2  # the two-hour-old row was pruned by the later call
    assert min(rows) == now.replace(second=0)
