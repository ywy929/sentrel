import hashlib
import re

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.identity.service_keys import generate_key
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_tenant, make_user

SP = "/api/v1/service-principals"
ME = "/api/v1/auth/me"
KEY_FORMAT = re.compile(r"^sk_[0-9a-f]{8}_[A-Za-z0-9_-]{43}$")


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def _admin_headers(tenant: Tenant) -> dict[str, str]:
    admin = await make_user(f"admin@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(admin, tenant)


def test_generate_key_format_and_hash() -> None:
    key, prefix, key_hash = generate_key()
    assert KEY_FORMAT.match(key), key
    assert key.startswith(prefix + "_")
    assert re.fullmatch(r"sk_[0-9a-f]{8}", prefix)
    assert key_hash == hashlib.sha256(key.encode()).hexdigest()
    assert generate_key()[0] != key


async def test_create_returns_key_once_and_list_never_does(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    headers = await _admin_headers(acme)
    created = await client.post(
        SP,
        json={"name": "ingest", "scopes": ["hierarchy:write", "hierarchy:read"]},
        headers=headers,
    )
    assert created.status_code == 201
    body = created.json()
    assert body["name"] == "ingest"
    assert body["scopes"] == ["hierarchy:read", "hierarchy:write"]
    assert KEY_FORMAT.match(body["key"])
    assert body["key"].startswith(body["keyPrefix"] + "_")

    listed = await client.get(SP, headers=headers)
    assert listed.status_code == 200
    items = listed.json()
    assert [i["id"] for i in items] == [body["id"]]
    assert "key" not in items[0]
    assert items[0]["keyPrefix"] == body["keyPrefix"]
    assert body["key"] not in listed.text


async def test_key_authenticates_with_its_scopes(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    headers = await _admin_headers(acme)
    created = (
        await client.post(
            SP, json={"name": "ingest", "scopes": ["hierarchy:read"]}, headers=headers
        )
    ).json()
    me = await client.get(ME, headers=_bearer(created["key"]))
    assert me.status_code == 200
    assert me.json() == {
        "kind": "service",
        "id": created["id"],
        "tenant": {"id": str(acme.id), "slug": "acme"},
        "scopes": ["hierarchy:read"],
        "platformAdmin": False,
        "role": None,
        "tenants": [],
    }
    # A key cannot manage keys: principals:manage is not a service scope.
    assert (await client.get(SP, headers=_bearer(created["key"]))).status_code == 403


async def test_unknown_scope_is_rejected_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    headers = await _admin_headers(acme)
    for scopes in (["hierarchy:read", "root"], ["principals:manage"], ["tenants:manage"]):
        r = await client.post(SP, json={"name": "ingest", "scopes": scopes}, headers=headers)
        assert r.status_code == 422, scopes
        assert r.json()["error"]["code"] == "validation_error"
    assert (await client.get(SP, headers=headers)).json() == []


async def test_revoked_key_is_401(client: httpx.AsyncClient, owner_conn: AsyncConnection) -> None:
    acme = await make_tenant("acme")
    headers = await _admin_headers(acme)
    created = (
        await client.post(
            SP, json={"name": "ingest", "scopes": ["hierarchy:read"]}, headers=headers
        )
    ).json()
    assert (await client.get(ME, headers=_bearer(created["key"]))).status_code == 200

    revoked = await client.delete(f"{SP}/{created['id']}", headers=headers)
    assert revoked.status_code == 204
    assert revoked.content == b""
    assert (await client.get(ME, headers=_bearer(created["key"]))).status_code == 401
    revoked_at = (
        await owner_conn.execute(
            text("select revoked_at from service_principals where id = :id"),
            {"id": created["id"]},
        )
    ).scalar_one()
    assert revoked_at is not None
    # Revoked keys are gone: no longer listed, and a second revoke is 404.
    assert (await client.get(SP, headers=headers)).json() == []
    assert (await client.delete(f"{SP}/{created['id']}", headers=headers)).status_code == 404


async def test_key_with_right_prefix_wrong_secret_is_401(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    _, key = await make_service_key(acme)
    assert (await client.get(ME, headers=_bearer(key))).status_code == 200
    prefix = key[:12]
    other_secret = generate_key()[0][12:]
    assert (await client.get(ME, headers=_bearer(prefix + other_secret))).status_code == 401
    for malformed in ("sk_", "sk_" + key[3:-1], key + "x", key.upper(), "sk_zzzzzzzz_" + key[12:]):
        assert (await client.get(ME, headers=_bearer(malformed))).status_code == 401, malformed


async def test_key_hash_not_plaintext_in_database(owner_conn: AsyncConnection) -> None:
    acme = await make_tenant("acme")
    principal, key = await make_service_key(acme)
    row = (
        await owner_conn.execute(
            text("select * from service_principals where id = :id"), {"id": principal.id}
        )
    ).one()
    stored = " ".join(str(v) for v in row)
    assert key not in stored
    assert key[12:] not in stored
    assert row.key_hash == hashlib.sha256(key.encode()).hexdigest()
    assert row.key_prefix == key[:11]


async def test_viewer_cannot_manage_service_principals(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    viewer = await make_user("viewer@cold.example", tenant=acme, role="viewer")
    headers = auth_headers(viewer, acme)
    principal, _ = await make_service_key(acme)
    responses = [
        await client.get(SP, headers=headers),
        await client.post(SP, json={"name": "x", "scopes": ["hierarchy:read"]}, headers=headers),
        await client.delete(f"{SP}/{principal.id}", headers=headers),
    ]
    assert [r.status_code for r in responses] == [403, 403, 403]
    assert all(r.json()["error"]["code"] == "forbidden" for r in responses)


async def test_other_tenants_principal_is_404_on_delete(
    client: httpx.AsyncClient,
    client_b: httpx.AsyncClient,
    tenant_b: Tenant,
    owner_conn: AsyncConnection,
) -> None:
    acme = await make_tenant("acme")
    headers = await _admin_headers(acme)
    theirs = (await client_b.post(SP, json={"name": "theirs", "scopes": ["hierarchy:read"]})).json()

    r = await client.delete(f"{SP}/{theirs['id']}", headers=headers)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    revoked_at = (
        await owner_conn.execute(
            text("select revoked_at from service_principals where id = :id"), {"id": theirs["id"]}
        )
    ).scalar_one()
    assert revoked_at is None
    assert (await client.get(ME, headers=_bearer(theirs["key"]))).json()["tenant"]["id"] == str(
        tenant_b.id
    )
    # Not listed for acme either; B still sees its own.
    assert (await client.get(SP, headers=headers)).json() == []
    assert [p["id"] for p in (await client_b.get(SP)).json()] == [theirs["id"]]

    assert (await client.delete(f"{SP}/not-a-uuid", headers=headers)).status_code == 422
