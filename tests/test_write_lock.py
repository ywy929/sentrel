"""The per-site write lock: default, scope, audit trail and the helper later tasks call."""

import uuid

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.control.write_lock import site_is_locked
from sentrel.db.session import tenant_session
from sentrel.identity.principal import ROLE_SCOPES, SERVICE_SCOPES
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_site, make_tenant, make_user

SITES = "/api/v1/sites"


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


def _lock_url(site_id: object) -> str:
    return f"{SITES}/{site_id}/write-lock"


async def test_new_site_is_write_locked(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = await client.post(
        SITES, json={"slug": "site-a", "name": "Site A", "timezone": "UTC"}, headers=h
    )
    assert created.json()["writeLocked"] is True
    site = await make_site(acme, "other")
    assert (await client.get(f"{SITES}/{site.id}", headers=h)).json()["writeLocked"] is True


async def test_arm_requires_control_arm_scope(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    for role in ("viewer", "operator"):
        h = await _headers(acme, role)
        r = await client.put(_lock_url(site.id), json={"locked": False}, headers=h)
        assert r.status_code == 403, role
    assert "control:arm" in ROLE_SCOPES["admin"]
    assert "control:arm" not in ROLE_SCOPES["operator"]
    assert "control:arm" not in SERVICE_SCOPES
    admin = await _headers(acme)
    r = await client.post(
        "/api/v1/service-principals",
        json={"name": "k", "scopes": ["control:arm"]},
        headers=admin,
    )
    assert r.status_code == 422
    _, key = await make_service_key(acme, scopes=("hierarchy:write",))
    r = await client.put(
        _lock_url(site.id), json={"locked": False}, headers={"Authorization": f"Bearer {key}"}
    )
    assert r.status_code == 403


async def test_toggle_writes_event_even_when_unchanged(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    for _ in range(2):
        r = await client.put(_lock_url(site.id), json={"locked": True}, headers=h)
        assert r.status_code == 200
        assert r.json()["writeLocked"] is True
    events = (await client.get(f"{_lock_url(site.id)}-events", headers=h)).json()["items"]
    assert len(events) == 2
    assert all(e["lockedBefore"] is True and e["lockedAfter"] is True for e in events)
    assert all(e["changedByUserId"] is not None for e in events)
    assert all(e["changedByPrincipalId"] is None for e in events)


async def test_toggle_changes_the_flag_and_helper(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    async with tenant_session(acme.id) as s:
        assert await site_is_locked(s, site.id, for_share=True) is True
    with caplog.at_level("INFO", logger="sentrel.control.write_lock"):
        r = await client.put(_lock_url(site.id), json={"locked": False}, headers=h)
    assert r.json()["writeLocked"] is False
    assert any(rec.getMessage() == "site write lock changed" for rec in caplog.records)
    async with tenant_session(acme.id) as s:
        assert await site_is_locked(s, site.id, for_share=False) is False
        assert await site_is_locked(s, uuid.uuid4(), for_share=False) is None
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 204
    async with tenant_session(acme.id) as s:
        assert await site_is_locked(s, site.id, for_share=True) is None


async def test_events_list_newest_first_and_paginated(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    for locked in (False, True, False):
        await client.put(_lock_url(site.id), json={"locked": locked}, headers=h)
    url = f"{_lock_url(site.id)}-events"
    first = (await client.get(url, params={"limit": 2}, headers=h)).json()
    assert [e["lockedAfter"] for e in first["items"]] == [False, True]
    assert first["nextCursor"] is not None
    second = (
        await client.get(url, params={"limit": 2, "cursor": first["nextCursor"]}, headers=h)
    ).json()
    assert [e["lockedAfter"] for e in second["items"]] == [False]
    assert second["nextCursor"] is None
    assert second["items"][0]["lockedBefore"] is True
    viewer = await _headers(acme, "viewer")
    assert (await client.get(url, headers=viewer)).status_code == 200


async def test_patch_site_cannot_change_write_lock(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme)
    r = await client.patch(f"{SITES}/{site.id}", json={"writeLocked": False}, headers=h)
    assert r.status_code == 422
    assert (await client.get(f"{SITES}/{site.id}", headers=h)).json()["writeLocked"] is True


async def test_cross_tenant_write_lock_404(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    borealis = await make_tenant("borealis")
    site = await make_site(borealis)
    h = await _headers(acme)
    r = await client.put(_lock_url(site.id), json={"locked": False}, headers=h)
    assert r.status_code == 404
    r = await client.get(f"{_lock_url(site.id)}-events", headers=h)
    assert r.status_code == 404
    mine = await make_site(acme)
    await client.delete(f"{SITES}/{mine.id}", headers=h)
    r = await client.put(_lock_url(mine.id), json={"locked": False}, headers=h)
    assert r.status_code == 404


async def test_event_requires_exactly_one_actor(owner_conn: AsyncConnection) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    for cols in ("", ", changed_by_user_id, changed_by_principal_id"):
        vals = "" if not cols else f", '{uuid.uuid4()}', '{uuid.uuid4()}'"
        with pytest.raises(IntegrityError, match="changed_by"):
            await owner_conn.execute(
                text(
                    "insert into site_write_lock_events "
                    f"(id, tenant_id, site_id, locked_before, locked_after{cols}) "
                    f"values (gen_random_uuid(), '{acme.id}', '{site.id}', true, true{vals})"
                )
            )
