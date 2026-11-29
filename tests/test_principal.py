from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import uuid4

import httpx
import jwt
from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.db.session import system_session
from sentrel.identity.deps import require
from sentrel.identity.models import Membership, User
from sentrel.identity.principal import ROLE_SCOPES, SERVICE_SCOPES, Principal
from sentrel.settings import Settings
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_tenant, make_user

ME = "/api/v1/auth/me"
ADMIN_SCOPES = [
    "alarms:read",
    "alarms:write",
    "commands:write",
    "control:arm",
    "hierarchy:read",
    "hierarchy:write",
    "integrations:manage",
    "members:manage",
    "principals:manage",
    "schedules:write",
    "telemetry:read",
]


async def _soft_delete_user(user: User) -> None:
    async with system_session() as s:
        await s.execute(update(User).where(User.id == user.id).values(deleted_at=datetime.now(UTC)))


async def _remove_membership(user: User) -> None:
    async with system_session() as s:
        await s.execute(delete(Membership).where(Membership.user_id == user.id))


def _inner(app: ASGIApp) -> FastAPI:
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    return inner


def _mount_write_route(app: ASGIApp) -> None:
    @_inner(app).post("/_test/write")
    async def _write(
        principal: Annotated[Principal, Depends(require("hierarchy:write"))],
    ) -> dict[str, str]:
        return {"id": str(principal.id)}


async def test_me_for_viewer(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    user = await make_user("viewer@cold.example", tenant=acme, role="viewer")
    r = await client.get(ME, headers=auth_headers(user, acme))
    assert r.status_code == 200
    assert r.json() == {
        "kind": "user",
        "id": str(user.id),
        "tenant": {"id": str(acme.id), "slug": "acme"},
        "scopes": ["alarms:read", "hierarchy:read", "telemetry:read"],
        "platformAdmin": False,
        "role": "viewer",
        "tenants": [{"id": str(acme.id), "slug": "acme", "name": acme.name, "role": "viewer"}],
    }


async def test_me_for_admin(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    user = await make_user("admin@cold.example", tenant=acme, role="admin")
    r = await client.get(ME, headers=auth_headers(user, acme))
    assert r.status_code == 200
    assert r.json()["scopes"] == ADMIN_SCOPES


async def test_missing_or_malformed_authorization_is_401(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    await make_user("admin@cold.example", tenant=acme)
    for headers in (
        {},
        {"Authorization": "Basic x"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer garbage"},
        {"Authorization": "Bearer a b"},
    ):
        r = await client.get(ME, headers=headers)
        assert r.status_code == 401, headers
        assert r.json()["error"]["code"] == "unauthenticated"


async def test_token_stops_working_when_user_is_deleted(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    user = await make_user("admin@cold.example", tenant=acme)
    headers = auth_headers(user, acme)
    assert (await client.get(ME, headers=headers)).status_code == 200
    await _soft_delete_user(user)
    assert (await client.get(ME, headers=headers)).status_code == 401


async def test_token_stops_working_when_membership_is_removed(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    user = await make_user("admin@cold.example", tenant=acme)
    headers = auth_headers(user, acme)
    assert (await client.get(ME, headers=headers)).status_code == 200
    await _remove_membership(user)
    assert (await client.get(ME, headers=headers)).status_code == 401


async def test_role_change_takes_effect_on_existing_token(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    user = await make_user("someone@cold.example", tenant=acme, role="viewer")
    headers = auth_headers(user, acme)
    assert (await client.get(ME, headers=headers)).json()["scopes"] == [
        "alarms:read",
        "hierarchy:read",
        "telemetry:read",
    ]
    async with system_session() as s:
        await s.execute(
            update(Membership).where(Membership.user_id == user.id).values(role="admin")
        )
    assert (await client.get(ME, headers=headers)).json()["scopes"] == ADMIN_SCOPES


async def test_platform_admin_can_act_in_tenant_via_header(client: httpx.AsyncClient) -> None:
    borealis = await make_tenant("borealis")
    root = await make_user("root@cold.example", platform_admin=True)

    plain = await client.get(ME, headers=auth_headers(root))
    assert plain.status_code == 200
    assert plain.json()["tenant"] is None
    assert plain.json()["scopes"] == ["tenants:manage"]
    assert plain.json()["platformAdmin"] is True

    acting = await client.get(ME, headers={**auth_headers(root), "X-Sentrel-Tenant": "borealis"})
    assert acting.status_code == 200
    assert acting.json()["tenant"] == {"id": str(borealis.id), "slug": "borealis"}
    assert acting.json()["scopes"] == sorted([*ADMIN_SCOPES, "tenants:manage"])

    unknown = await client.get(ME, headers={**auth_headers(root), "X-Sentrel-Tenant": "nowhere"})
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "not_found"

    async with system_session() as s:
        await s.execute(
            text("update tenants set deleted_at = now() where id = :id"), {"id": borealis.id}
        )
    gone = await client.get(ME, headers={**auth_headers(root), "X-Sentrel-Tenant": "borealis"})
    assert gone.status_code == 404


async def test_tenant_header_is_ignored_for_normal_users(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    await make_tenant("borealis")
    user = await make_user("admin@cold.example", tenant=acme, role="admin")
    r = await client.get(ME, headers={**auth_headers(user, acme), "X-Sentrel-Tenant": "borealis"})
    assert r.status_code == 200
    assert r.json()["tenant"] == {"id": str(acme.id), "slug": "acme"}
    assert "tenants:manage" not in r.json()["scopes"]

    _, key = await make_service_key(acme)
    r = await client.get(
        ME, headers={"Authorization": f"Bearer {key}", "X-Sentrel-Tenant": "borealis"}
    )
    assert r.status_code == 200
    assert r.json()["tenant"]["slug"] == "acme"


async def test_require_scope_returns_403(app: ASGIApp, client: httpx.AsyncClient) -> None:
    _mount_write_route(app)
    acme = await make_tenant("acme")
    viewer = await make_user("viewer@cold.example", tenant=acme, role="viewer")
    admin = await make_user("admin@cold.example", tenant=acme, role="admin")

    denied = await client.post("/_test/write", headers=auth_headers(viewer, acme))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"

    allowed = await client.post("/_test/write", headers=auth_headers(admin, acme))
    assert allowed.status_code == 200

    anonymous = await client.post("/_test/write")
    assert anonymous.status_code == 401


async def test_token_and_key_stop_working_when_tenant_is_deleted(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    user = await make_user("admin@cold.example", tenant=acme)
    _, key = await make_service_key(acme)
    token_headers = auth_headers(user, acme)
    key_headers = {"Authorization": f"Bearer {key}"}
    assert (await client.get(ME, headers=token_headers)).status_code == 200
    assert (await client.get(ME, headers=key_headers)).status_code == 200

    await owner_conn.execute(
        text("update tenants set deleted_at = now() where id = :id"), {"id": acme.id}
    )
    assert (await client.get(ME, headers=token_headers)).status_code == 401
    assert (await client.get(ME, headers=key_headers)).status_code == 401


async def test_all_401_bodies_are_identical(
    app: ASGIApp, client: httpx.AsyncClient, test_settings: Settings, owner_conn: AsyncConnection
) -> None:
    @_inner(app).get("/_test/http401")
    async def _http401() -> None:
        raise HTTPException(status_code=401, detail="a different, revealing message")

    acme = await make_tenant("acme")
    gone_tenant = await make_tenant("gone")
    deleted = await make_user("deleted@cold.example", tenant=acme)
    unmembered = await make_user("unmembered@cold.example", tenant=acme)
    homeless = await make_user("homeless@cold.example")
    in_gone = await make_user("ingone@cold.example", tenant=gone_tenant)
    revoked, revoked_key = await make_service_key(acme, name="revoked")
    _, live_key = await make_service_key(acme, name="live")
    _, gone_key = await make_service_key(gone_tenant, name="gone")

    deleted_headers = auth_headers(deleted, acme)
    unmembered_headers = auth_headers(unmembered, acme)
    gone_headers = auth_headers(in_gone, gone_tenant)
    await _soft_delete_user(deleted)
    await _remove_membership(unmembered)
    await owner_conn.execute(
        text("update service_principals set revoked_at = now() where id = :id"),
        {"id": revoked.id},
    )
    await owner_conn.execute(
        text("update tenants set deleted_at = now() where id = :id"), {"id": gone_tenant.id}
    )

    now = datetime.now(UTC)
    expired = jwt.encode(
        {
            "sub": str(deleted.id),
            "tid": str(acme.id),
            "iat": now - timedelta(hours=2),
            "exp": now - timedelta(hours=1),
        },
        test_settings.jwt_secret,
        algorithm="HS256",
    )
    unknown_user = jwt.encode(
        {"sub": str(uuid4()), "tid": None, "iat": now, "exp": now + timedelta(hours=1)},
        test_settings.jwt_secret,
        algorithm="HS256",
    )
    wrong_secret = live_key[:-4] + ("AAAA" if not live_key.endswith("AAAA") else "BBBB")

    def bearer(credential: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {credential}"}

    cases: dict[str, httpx.Response] = {
        "no header": await client.get(ME),
        "basic": await client.get(ME, headers={"Authorization": "Basic x"}),
        "bearer only": await client.get(ME, headers={"Authorization": "Bearer"}),
        "garbage token": await client.get(ME, headers=bearer("garbage")),
        "expired token": await client.get(ME, headers=bearer(expired)),
        "unknown user": await client.get(ME, headers=bearer(unknown_user)),
        "deleted user": await client.get(ME, headers=deleted_headers),
        "membership removed": await client.get(ME, headers=unmembered_headers),
        "no tenant, not admin": await client.get(ME, headers=auth_headers(homeless)),
        "deleted tenant token": await client.get(ME, headers=gone_headers),
        "revoked key": await client.get(ME, headers=bearer(revoked_key)),
        "key wrong secret": await client.get(ME, headers=bearer(wrong_secret)),
        "malformed key": await client.get(ME, headers=bearer("sk_nothex!_short")),
        "unknown key prefix": await client.get(ME, headers=bearer("sk_00000000_" + "A" * 43)),
        "deleted tenant key": await client.get(ME, headers=bearer(gone_key)),
        "login failure": await client.post(
            "/api/v1/auth/login", json={"email": "nobody@cold.example", "password": "x"}
        ),
        "HTTPException(401)": await client.get("/_test/http401"),
    }
    assert {name: r.status_code for name, r in cases.items()} == dict.fromkeys(cases, 401)
    bodies = {r.content for r in cases.values()}
    assert len(bodies) == 1, {name: r.content for name, r in cases.items()}


def test_require_records_its_scope_on_the_dependency() -> None:
    dependency = require("x")
    assert dependency.__sentrel_scope__ == "x"
    assert require("hierarchy:write").__sentrel_scope__ == "hierarchy:write"


def test_events_write_is_a_service_scope_no_role_holds() -> None:
    assert "events:write" in SERVICE_SCOPES
    assert all("events:write" not in scopes for scopes in ROLE_SCOPES.values())


def test_mcp_use_is_a_service_scope_no_role_holds() -> None:
    assert "mcp:use" in SERVICE_SCOPES
    assert all("mcp:use" not in scopes for scopes in ROLE_SCOPES.values())
