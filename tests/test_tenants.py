from uuid import uuid4

import httpx

from tests.conftest import auth_headers
from tests.factories import make_tenant, make_user

URL = "/api/v1/tenants"


async def _as_platform_admin(client: httpx.AsyncClient) -> None:
    admin = await make_user("root@platform.example", platform_admin=True)
    client.headers.update(auth_headers(admin))


async def test_create_get_patch_delete(client: httpx.AsyncClient) -> None:
    await _as_platform_admin(client)
    created = await client.post(URL, json={"slug": "acme-cold", "name": "Acme Cold"})
    assert created.status_code == 201
    body = created.json()
    assert body["slug"] == "acme-cold"
    assert body["name"] == "Acme Cold"
    assert {"id", "createdAt", "updatedAt"} <= body.keys()

    got = await client.get(f"{URL}/{body['id']}")
    assert got.status_code == 200
    assert got.json() == body

    patched = await client.patch(f"{URL}/{body['id']}", json={"name": "Acme Chilled"})
    assert patched.status_code == 200
    assert patched.json()["name"] == "Acme Chilled"
    assert patched.json()["slug"] == "acme-cold"

    deleted = await client.delete(f"{URL}/{body['id']}")
    assert deleted.status_code == 204
    assert (await client.get(f"{URL}/{body['id']}")).status_code == 404


async def test_non_platform_admin_is_403(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("admin@acme.example", tenant=tenant, role="admin")
    client.headers.update(auth_headers(user, tenant))
    for resp in (
        await client.get(URL),
        await client.post(URL, json={"slug": "other", "name": "Other"}),
        await client.get(f"{URL}/{tenant.id}"),
        await client.delete(f"{URL}/{tenant.id}"),
    ):
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "forbidden"


async def test_unauthenticated_is_401(client: httpx.AsyncClient) -> None:
    assert (await client.get(URL)).status_code == 401


async def test_duplicate_slug_is_409_and_reusable_after_delete(client: httpx.AsyncClient) -> None:
    await _as_platform_admin(client)
    first = (await client.post(URL, json={"slug": "acme", "name": "One"})).json()
    dup = await client.post(URL, json={"slug": "acme", "name": "Two"})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "slug_taken"
    assert (await client.delete(f"{URL}/{first['id']}")).status_code == 204
    again = await client.post(URL, json={"slug": "acme", "name": "Three"})
    assert again.status_code == 201
    assert again.json()["id"] != first["id"]


async def test_blank_or_overlong_name_is_422_and_names_are_stored_trimmed(
    client: httpx.AsyncClient,
) -> None:
    await _as_platform_admin(client)
    tenant = (await client.post(URL, json={"slug": "acme", "name": "  Acme  "})).json()
    assert tenant["name"] == "Acme"
    for name in ("   ", "", "x" * 81):
        resp = await client.post(URL, json={"slug": "other", "name": name})
        assert resp.status_code == 422, name
        assert resp.json()["error"]["code"] == "validation_error"
        resp = await client.patch(f"{URL}/{tenant['id']}", json={"name": name})
        assert resp.status_code == 422, name
        assert resp.json()["error"]["code"] == "validation_error"
    patched = await client.patch(f"{URL}/{tenant['id']}", json={"name": f" {'x' * 80} "})
    assert patched.status_code == 200
    assert patched.json()["name"] == "x" * 80


async def test_invalid_slugs_are_422(client: httpx.AsyncClient) -> None:
    await _as_platform_admin(client)
    for slug in ("A", "ab", "has space", "-lead", "trail-", "a" * 41, "UPPER", "dou--ble"):
        resp = await client.post(URL, json={"slug": slug, "name": "X"})
        assert resp.status_code == 422, slug
        assert resp.json()["error"]["code"] == "validation_error"


async def test_non_uuid_id_is_422_and_unknown_uuid_is_404(client: httpx.AsyncClient) -> None:
    await _as_platform_admin(client)
    for method in ("get", "patch", "delete"):
        bad = await client.request(method, f"{URL}/not-a-uuid", json={"name": "x"})
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "validation_error"
        unknown = await client.request(method, f"{URL}/{uuid4()}", json={"name": "x"})
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "not_found"


async def test_deleted_tenant_is_absent_from_list_and_404_on_get(client: httpx.AsyncClient) -> None:
    await _as_platform_admin(client)
    keep = (await client.post(URL, json={"slug": "keep", "name": "Keep"})).json()
    gone = (await client.post(URL, json={"slug": "gone", "name": "Gone"})).json()
    assert (await client.delete(f"{URL}/{gone['id']}")).status_code == 204
    listed = (await client.get(URL)).json()["items"]
    assert [t["id"] for t in listed] == [keep["id"]]
    assert (await client.get(f"{URL}/{gone['id']}")).status_code == 404
    assert (await client.delete(f"{URL}/{gone['id']}")).status_code == 404
    assert (await client.patch(f"{URL}/{gone['id']}", json={"name": "x"})).status_code == 404


async def test_patch_rejects_unknown_fields_and_changes_nothing(client: httpx.AsyncClient) -> None:
    await _as_platform_admin(client)
    created = (await client.post(URL, json={"slug": "acme-cold", "name": "Acme Cold"})).json()
    r = await client.patch(f"{URL}/{created['id']}", json={"name": "X", "slug": "new-slug"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"
    assert (await client.get(f"{URL}/{created['id']}")).json() == created
