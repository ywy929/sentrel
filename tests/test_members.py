import re
from typing import Any

import httpx
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.identity.models import ROLES
from sentrel.identity.principal import ROLE_SCOPES
from sentrel.tenancy.models import Tenant
from tests.conftest import Database, auth_headers
from tests.factories import make_tenant, make_user

MEMBERS = "/api/v1/members"
LOGIN = "/api/v1/auth/login"
PASSWORD = "a long password"


async def _admin(tenant: Tenant) -> dict[str, str]:
    admin = await make_user(f"admin@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(admin, tenant)


def _new(email: str, role: str = "viewer") -> dict[str, str]:
    return {"email": email, "role": role, "displayName": "Someone", "password": PASSWORD}


async def _role_in_db(conn: AsyncConnection, member_id: str) -> str | None:
    result = await conn.execute(
        text("select role from memberships where id = :id"), {"id": member_id}
    )
    return result.scalar_one_or_none()


async def test_add_new_user_as_member_and_they_can_login(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    r = await client.post(
        MEMBERS,
        json={
            "email": " New.Person@Acme.example ",
            "role": "operator",
            "displayName": "New Person",
            "password": PASSWORD,
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email"] == "new.person@acme.example"
    assert body["displayName"] == "New Person"
    assert body["role"] == "operator"
    assert body["id"] != body["userId"]
    login = await client.post(
        LOGIN, json={"email": "new.person@acme.example", "password": PASSWORD}
    )
    assert login.status_code == 200


async def test_add_new_user_without_password_is_422(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    for body in (
        {"email": "x@acme.example", "role": "viewer", "displayName": "X"},
        {"email": "x@acme.example", "role": "viewer", "password": PASSWORD},
    ):
        r = await client.post(MEMBERS, json=body, headers=headers)
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "validation_error"


async def test_add_existing_user_attaches_and_keeps_their_password(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    other = await make_tenant("other")
    headers = await _admin(acme)
    await make_user("shared@x.example", "original password", tenant=other, role="viewer")
    r = await client.post(
        MEMBERS,
        json={
            "email": "Shared@X.example",
            "role": "viewer",
            "displayName": "Ignored",
            "password": "different password",
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["displayName"] == "shared"
    ok = await client.post(
        LOGIN, json={"email": "shared@x.example", "password": "original password", "tenant": "acme"}
    )
    assert ok.status_code == 200
    bad = await client.post(
        LOGIN,
        json={"email": "shared@x.example", "password": "different password", "tenant": "acme"},
    )
    assert bad.status_code == 401


async def test_add_same_user_twice_is_409_already_member(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    body = _new("p@acme.example")
    assert (await client.post(MEMBERS, json=body, headers=headers)).status_code == 201
    r = await client.post(MEMBERS, json=body, headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "already_member"


async def test_invalid_role_is_422(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    r = await client.post(MEMBERS, json=_new("p@acme.example", "owner"), headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


async def test_weak_password_is_400_weak_password(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    body = {**_new("p@acme.example"), "password": "short"}
    r = await client.post(MEMBERS, json=body, headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "weak_password"


async def test_list_shows_only_this_tenants_members(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    acme = await make_tenant("acme")
    headers = await _admin(acme)
    await make_user("v@acme.example", tenant=acme, role="viewer")
    r = await client.get(MEMBERS, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["nextCursor"] is None
    assert sorted(i["email"] for i in body["items"]) == ["admin@acme.example", "v@acme.example"]
    assert set(body["items"][0]) == {"id", "userId", "email", "displayName", "role"}
    rb = await client_b.get(MEMBERS)
    assert [i["email"] for i in rb.json()["items"]] == ["admin@borealis.example"]


async def test_patch_role(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    v = (await client.post(MEMBERS, json=_new("v@acme.example"), headers=headers)).json()
    r = await client.patch(f"{MEMBERS}/{v['id']}", json={"role": "operator"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "operator"
    assert r.json()["id"] == v["id"]
    bad = await client.patch(f"{MEMBERS}/{v['id']}", json={"role": "owner"}, headers=headers)
    assert bad.status_code == 422


async def test_cannot_demote_or_remove_last_admin(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    admin_id = (await client.get(MEMBERS, headers=headers)).json()["items"][0]["id"]
    r = await client.patch(f"{MEMBERS}/{admin_id}", json={"role": "viewer"}, headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "last_admin"
    r = await client.delete(f"{MEMBERS}/{admin_id}", headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "last_admin"
    noop = await client.patch(f"{MEMBERS}/{admin_id}", json={"role": "admin"}, headers=headers)
    assert noop.status_code == 200


async def test_can_remove_admin_when_another_admin_exists(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    second = (
        await client.post(MEMBERS, json=_new("a2@acme.example", "admin"), headers=headers)
    ).json()
    r = await client.delete(f"{MEMBERS}/{second['id']}", headers=headers)
    assert r.status_code == 204
    items = (await client.get(MEMBERS, headers=headers)).json()["items"]
    assert [i["email"] for i in items] == ["admin@acme.example"]
    # The user still exists; only the membership went, so they can be attached again.
    again = await client.post(
        MEMBERS, json={"email": "a2@acme.example", "role": "viewer"}, headers=headers
    )
    assert again.status_code == 201


async def test_other_tenants_member_id_is_404_on_patch_and_delete_and_unchanged(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    headers = await _admin(await make_tenant("acme"))
    theirs = (await client.post(MEMBERS, json=_new("v@acme.example"), headers=headers)).json()
    r = await client_b.patch(f"{MEMBERS}/{theirs['id']}", json={"role": "admin"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    r = await client_b.delete(f"{MEMBERS}/{theirs['id']}")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    assert await _role_in_db(owner_conn, theirs["id"]) == "viewer"


async def test_viewer_and_operator_are_403(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    for role in ("viewer", "operator"):
        user = await make_user(f"{role}@acme.example", tenant=acme, role=role)
        headers = auth_headers(user, acme)
        assert (await client.get(MEMBERS, headers=headers)).status_code == 403
        r = await client.post(
            MEMBERS, json={"email": "z@acme.example", "role": "viewer"}, headers=headers
        )
        assert r.status_code == 403


async def test_tenantless_platform_admin_gets_tenant_required(client: httpx.AsyncClient) -> None:
    root = await make_user("root@platform.example", platform_admin=True)
    r = await client.get(MEMBERS, headers=auth_headers(root))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "tenant_required"


async def test_patch_rejects_unknown_fields_and_changes_nothing(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    headers = await _admin(await make_tenant("acme"))
    v = (await client.post(MEMBERS, json=_new("v@acme.example"), headers=headers)).json()
    r = await client.patch(
        f"{MEMBERS}/{v['id']}",
        json={"role": "admin", "email": "other@acme.example"},
        headers=headers,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"
    assert await _role_in_db(owner_conn, v["id"]) == "viewer"


async def test_list_survives_a_user_deleted_while_it_runs(
    client: httpx.AsyncClient, app_engine: AsyncEngine, database: Database
) -> None:
    """A user soft-deleted (and committed) right after the page of memberships is read.

    The list must still answer 200 from one consistent read, not fail looking the user up.
    """
    acme = await make_tenant("acme")
    headers = await _admin(acme)
    await make_user("v@acme.example", tenant=acme, role="viewer")
    fired: list[str] = []

    def delete_viewer_after_page(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        if not fired and "ORDER BY memberships.created_at" in statement:
            fired.append(statement)
            database.psql(
                "update users set deleted_at = now() where email = 'v@acme.example';",
                dbname="sentrel",
            )

    event.listen(app_engine.sync_engine, "after_cursor_execute", delete_viewer_after_page)
    try:
        r = await client.get(MEMBERS, headers=headers)
    finally:
        event.remove(app_engine.sync_engine, "after_cursor_execute", delete_viewer_after_page)
    assert fired, "the page query never ran"
    assert r.status_code == 200, r.text
    emails = sorted(i["email"] for i in r.json()["items"])
    assert emails == ["admin@acme.example", "v@acme.example"]  # the statement's own snapshot
    after = await client.get(MEMBERS, headers=headers)
    assert [i["email"] for i in after.json()["items"]] == ["admin@acme.example"]


async def test_list_pages_through_members(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    headers = await _admin(acme)
    for n in range(4):
        await make_user(f"v{n}@acme.example", tenant=acme, role="viewer")
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params = {"limit": "2"} | ({"cursor": cursor} if cursor else {})
        body = (await client.get(MEMBERS, params=params, headers=headers)).json()
        seen += [i["email"] for i in body["items"]]
        cursor = body["nextCursor"]
        if cursor is None:
            break
    assert len(seen) == 5
    assert sorted(seen) == sorted(["admin@acme.example", *(f"v{n}@acme.example" for n in range(4))])


async def test_blank_display_name_is_422_and_names_are_stored_trimmed(
    client: httpx.AsyncClient,
) -> None:
    headers = await _admin(await make_tenant("acme"))
    for name in ("   ", "", "x" * 81):
        body = {**_new("p@acme.example"), "displayName": name}
        r = await client.post(MEMBERS, json=body, headers=headers)
        assert r.status_code == 422, name
        assert r.json()["error"]["code"] == "validation_error"
    ok = await client.post(
        MEMBERS, json={**_new("p@acme.example"), "displayName": "  Pat  "}, headers=headers
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["displayName"] == "Pat"


async def test_invalid_email_is_422(client: httpx.AsyncClient) -> None:
    headers = await _admin(await make_tenant("acme"))
    local = "x" * 64
    too_long = f"{local}@{'d' * (254 - len(local))}"  # 255 characters
    for email in ("   ", "no-at-sign", "@acme.example", "p@", "a@b@acme.example", too_long):
        r = await client.post(MEMBERS, json=_new(email), headers=headers)
        assert r.status_code == 422, email
        assert r.json()["error"]["code"] == "validation_error"
    longest = f"{local}@{'d' * (253 - len(local))}"  # 254 characters
    assert (await client.post(MEMBERS, json=_new(longest), headers=headers)).status_code == 201


async def test_login_with_an_invalid_email_is_the_standard_401(client: httpx.AsyncClient) -> None:
    for email in ("no-at-sign", "   "):
        r = await client.post(LOGIN, json={"email": email, "password": PASSWORD})
        assert r.status_code == 401, email
        assert r.json()["error"]["code"] == "unauthenticated"


async def test_roles_match_the_migrated_check_constraint(owner_conn: AsyncConnection) -> None:
    definition = (
        await owner_conn.execute(
            text(
                "select pg_get_constraintdef(oid) from pg_constraint "
                "where conrelid = 'memberships'::regclass and conname like '%role_valid'"
            )
        )
    ).scalar_one()
    assert re.findall(r"'([a-z]+)'::text", definition) == list(ROLES)


def test_role_scopes_are_keyed_by_exactly_the_roles() -> None:
    assert set(ROLE_SCOPES) == set(ROLES)
