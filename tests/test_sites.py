import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_site, make_tenant, make_user

SITES = "/api/v1/sites"
NEW = {"slug": "depot-north", "name": "Depot North", "timezone": "Asia/Kuala_Lumpur"}


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def test_create_get_list_patch_delete(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = await client.post(SITES, json=NEW, headers=h)
    assert created.status_code == 201
    body = created.json()
    assert body["slug"] == "depot-north"
    assert body["timezone"] == "Asia/Kuala_Lumpur"
    site_id = body["id"]

    assert (await client.get(f"{SITES}/{site_id}", headers=h)).json()["name"] == "Depot North"
    listed = (await client.get(SITES, headers=h)).json()
    assert [i["id"] for i in listed["items"]] == [site_id]
    assert listed["nextCursor"] is None

    patched = await client.patch(
        f"{SITES}/{site_id}", json={"name": "North Depot", "timezone": "Europe/Oslo"}, headers=h
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "North Depot"
    assert patched.json()["timezone"] == "Europe/Oslo"
    assert patched.json()["slug"] == "depot-north"

    for bad in ({}, {"slug": "other-slug"}, {"name": "x", "slug": "other-slug"}):
        r = await client.patch(f"{SITES}/{site_id}", json=bad, headers=h)
        assert r.status_code == 422, bad
        assert r.json()["error"]["code"] == "validation_error"

    assert (await client.delete(f"{SITES}/{site_id}", headers=h)).status_code == 204
    assert (await client.get(f"{SITES}/{site_id}", headers=h)).status_code == 404
    assert (await client.get(SITES, headers=h)).json()["items"] == []
    assert (await client.get(f"{SITES}/not-a-uuid", headers=h)).status_code == 422


async def test_viewer_can_read_but_not_write(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    h = await _headers(acme, "viewer")
    assert (await client.get(SITES, headers=h)).status_code == 200
    assert (await client.get(f"{SITES}/{site.id}", headers=h)).status_code == 200
    assert (await client.post(SITES, json=NEW, headers=h)).status_code == 403
    r = await client.patch(f"{SITES}/{site.id}", json={"name": "x"}, headers=h)
    assert r.status_code == 403
    assert (await client.delete(f"{SITES}/{site.id}", headers=h)).status_code == 403


async def test_service_key_with_read_scope_can_list_but_not_create(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    await make_site(acme)
    _, key = await make_service_key(acme, ("hierarchy:read",))
    h = {"Authorization": f"Bearer {key}"}
    listed = await client.get(SITES, headers=h)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1
    assert (await client.post(SITES, json=NEW, headers=h)).status_code == 403


async def test_same_slug_allowed_in_two_tenants_but_not_twice_in_one(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    assert (await client.post(SITES, json=NEW, headers=h)).status_code == 201
    assert (await client_b.post(SITES, json=NEW)).status_code == 201
    dup = await client.post(SITES, json=NEW, headers=h)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "slug_taken"


async def test_slug_reusable_after_delete(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    first = (await client.post(SITES, json=NEW, headers=h)).json()
    assert (await client.delete(f"{SITES}/{first['id']}", headers=h)).status_code == 204
    again = await client.post(SITES, json=NEW, headers=h)
    assert again.status_code == 201
    assert again.json()["id"] != first["id"]


async def test_blank_or_overlong_name_is_422_and_names_are_stored_trimmed(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site = await make_site(acme)
    for name in ("   ", "", "x" * 81):
        r = await client.post(SITES, json={**NEW, "name": name}, headers=h)
        assert r.status_code == 422, name
        assert r.json()["error"]["code"] == "validation_error"
        r = await client.patch(f"{SITES}/{site.id}", json={"name": name}, headers=h)
        assert r.status_code == 422, name
        assert r.json()["error"]["code"] == "validation_error"
    created = await client.post(
        SITES, json={**NEW, "slug": "depot-east", "name": "  East  "}, headers=h
    )
    assert created.status_code == 201
    assert created.json()["name"] == "East"
    patched = await client.patch(f"{SITES}/{site.id}", json={"name": " West "}, headers=h)
    assert patched.json()["name"] == "West"


async def test_invalid_timezone_is_422(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site = await make_site(acme)
    # The lower-cased names resolve on a case-insensitive filesystem but not on the Linux image.
    for tz in ("Mars/Olympus", "", "America", "../etc/passwd", "america/new_york", "utc"):
        r = await client.post(SITES, json={**NEW, "timezone": tz}, headers=h)
        assert r.status_code == 422, tz
        assert r.json()["error"]["code"] == "validation_error"
        r = await client.patch(f"{SITES}/{site.id}", json={"timezone": tz}, headers=h)
        assert r.status_code == 422, tz


async def test_canonical_timezones_are_accepted(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    for n, tz in enumerate(("America/New_York", "UTC")):
        r = await client.post(SITES, json={**NEW, "slug": f"depot-{n}", "timezone": tz}, headers=h)
        assert r.status_code == 201, tz
        assert r.json()["timezone"] == tz


async def test_other_tenants_site_is_404_on_get_patch_delete_and_unchanged(
    client_b: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme, "depot-north", "Depot North")
    url = f"{SITES}/{site.id}"
    for r in (
        await client_b.get(url),
        await client_b.patch(url, json={"name": "Hijacked"}),
        await client_b.delete(url),
    ):
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
    row = (
        await owner_conn.execute(
            text("select name, deleted_at from sites where id = :id"), {"id": site.id}
        )
    ).one()
    assert row.name == "Depot North"
    assert row.deleted_at is None


async def test_list_never_includes_other_tenants_sites(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    await make_site(acme, "depot-north")
    await make_site(acme, "depot-south")
    r = await client_b.get(SITES)
    assert r.status_code == 200
    assert r.json()["items"] == []
    await client_b.post(SITES, json={**NEW, "slug": "harbour"})
    h = await _headers(acme)
    slugs = [i["slug"] for i in (await client.get(SITES, headers=h)).json()["items"]]
    assert sorted(slugs) == ["depot-north", "depot-south"]


async def test_platform_admin_without_tenant_gets_400_tenant_required(
    client: httpx.AsyncClient,
) -> None:
    root = await make_user("root@platform.example", platform_admin=True)
    h = auth_headers(root)
    for r in (await client.get(SITES, headers=h), await client.post(SITES, json=NEW, headers=h)):
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "tenant_required"
