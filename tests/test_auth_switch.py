"""The caller's tenants on /auth/me, and switching the token to another of them."""

from datetime import UTC, datetime, timedelta

import httpx
import jwt

from sentrel.db.session import system_session
from sentrel.identity.models import Membership
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_tenant, make_user

ME = "/api/v1/auth/me"
SWITCH = "/api/v1/auth/switch"


async def _two_tenant_user() -> tuple[dict[str, str], Tenant, Tenant]:
    north = await make_tenant("northwind", "Northwind Cold Storage")
    harbour = await make_tenant("harbour", "Harbour Foods")
    user = await make_user("sam@example.com", tenant=north, role="operator")
    async with system_session() as s:
        s.add(Membership(tenant_id=harbour.id, user_id=user.id, role="viewer"))
    return auth_headers(user, north), north, harbour


async def test_me_lists_the_role_and_every_live_membership(client: httpx.AsyncClient) -> None:
    h, north, harbour = await _two_tenant_user()
    body = (await client.get(ME, headers=h)).json()
    assert body["role"] == "operator"
    assert body["tenants"] == [
        {"id": str(harbour.id), "slug": "harbour", "name": "Harbour Foods", "role": "viewer"},
        {
            "id": str(north.id),
            "slug": "northwind",
            "name": "Northwind Cold Storage",
            "role": "operator",
        },
    ]


async def test_switch_issues_a_token_for_another_membership(client: httpx.AsyncClient) -> None:
    h, _, harbour = await _two_tenant_user()
    r = await client.post(SWITCH, json={"tenant": "harbour"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tenant"] == {"id": str(harbour.id), "slug": "harbour"}
    switched = {"Authorization": f"Bearer {body['accessToken']}"}
    me = (await client.get(ME, headers=switched)).json()
    assert me["tenant"]["slug"] == "harbour"
    assert me["role"] == "viewer"
    assert "alarms:write" not in me["scopes"]


async def test_switch_to_a_tenant_the_user_does_not_belong_to_is_401(
    client: httpx.AsyncClient,
) -> None:
    h, _, _ = await _two_tenant_user()
    await make_tenant("elsewhere")
    assert (await client.post(SWITCH, json={"tenant": "elsewhere"}, headers=h)).status_code == 401
    assert (await client.post(SWITCH, json={"tenant": "nowhere"}, headers=h)).status_code == 401


async def test_switch_to_a_deleted_tenant_is_401(client: httpx.AsyncClient) -> None:
    h, _, harbour = await _two_tenant_user()
    async with system_session() as s:
        row = await s.get(Tenant, harbour.id)
        assert row is not None
        row.deleted_at = datetime.now(UTC)
    assert (await client.post(SWITCH, json={"tenant": "harbour"}, headers=h)).status_code == 401
    assert [t["slug"] for t in (await client.get(ME, headers=h)).json()["tenants"]] == ["northwind"]


async def test_a_service_key_cannot_switch_and_has_no_role_or_tenants(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    _, key = await make_service_key(acme)
    h = {"Authorization": f"Bearer {key}"}
    me = (await client.get(ME, headers=h)).json()
    assert me["role"] is None
    assert me["tenants"] == []
    assert (await client.post(SWITCH, json={"tenant": "acme"}, headers=h)).status_code == 403


async def test_switch_needs_a_credential(client: httpx.AsyncClient) -> None:
    assert (await client.post(SWITCH, json={"tenant": "acme"})).status_code == 401


def _exp(token: str) -> int:
    return int(jwt.decode(token, options={"verify_signature": False})["exp"])


async def test_a_switched_token_keeps_the_presented_tokens_expiry(
    client: httpx.AsyncClient, test_settings: Settings
) -> None:
    # A switch is not a refresh: chained switches never outlive the token signed in with.
    north = await make_tenant("northwind", "Northwind Cold Storage")
    harbour = await make_tenant("harbour", "Harbour Foods")
    user = await make_user("sam@example.com", tenant=north, role="operator")
    async with system_session() as s:
        s.add(Membership(tenant_id=harbour.id, user_id=user.id, role="viewer"))
    expires_soon = datetime.now(UTC) + timedelta(seconds=30)
    token = jwt.encode(
        {"sub": str(user.id), "tid": str(north.id), "iat": datetime.now(UTC), "exp": expires_soon},
        test_settings.jwt_secret,
        algorithm="HS256",
    )
    first = await client.post(
        SWITCH, json={"tenant": "harbour"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert first.status_code == 200, first.text
    switched = first.json()["accessToken"]
    assert _exp(switched) == _exp(token)
    assert 0 < first.json()["expiresIn"] <= 30
    back = await client.post(
        SWITCH, json={"tenant": "northwind"}, headers={"Authorization": f"Bearer {switched}"}
    )
    assert _exp(back.json()["accessToken"]) == _exp(token)


async def test_switching_to_the_current_tenant_is_refused(client: httpx.AsyncClient) -> None:
    h, _, _ = await _two_tenant_user()
    r = await client.post(SWITCH, json={"tenant": "northwind"}, headers=h)
    assert r.status_code == 409
