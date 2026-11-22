"""The assistant grant: a short MCP-only credential bound to the asking user's tenant."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.identity.principal import ROLE_SCOPES, Principal
from sentrel.mcp import grant as grant_module
from sentrel.mcp.grant import decode_grant, issue_grant
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_tenant, make_user
from tests.mcp_helpers import BASE, mcp_session, text_of

READ_SCOPES = frozenset({"hierarchy:read", "telemetry:read", "alarms:read"})
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "probe", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _user(tenant: Tenant, user_id: uuid.UUID, role: str) -> Principal:
    return Principal(
        kind="user",
        id=user_id,
        tenant_id=tenant.id,
        scopes=ROLE_SCOPES[role],
        platform_admin=False,
    )


async def _post_mcp(door: ASGIApp, bearer: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=door)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        return await client.post(
            "/mcp",
            json=INITIALIZE,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {bearer}"},
        )


async def test_grant_round_trip_scopes_are_user_read_scopes_plus_mcp(
    test_settings: Settings,
) -> None:
    tenant = await make_tenant("acme")
    for role in ("viewer", "admin"):
        user_id = uuid.uuid4()
        token = issue_grant(_user(tenant, user_id, role), test_settings)
        principal = decode_grant(token, test_settings)
        assert principal == Principal(
            kind="user",
            id=user_id,
            tenant_id=tenant.id,
            scopes=READ_SCOPES | {"mcp:use"},
            platform_admin=False,
        ), role
    assert decode_grant("not-a-jwt", test_settings) is None
    other = test_settings.model_copy(update={"jwt_secret": "x" * 48})
    assert decode_grant(token, other) is None


async def test_grant_refused_as_rest_bearer_401(
    client: httpx.AsyncClient, test_settings: Settings
) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    own = await client.get("/api/v1/auth/me", headers=auth_headers(user, tenant))
    assert own.status_code == 200
    token = issue_grant(_user(tenant, user.id, "viewer"), test_settings)
    response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


async def test_user_token_still_401_at_mcp(door: ASGIApp, test_settings: Settings) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("admin@acme.example", tenant=tenant, role="admin")
    token = auth_headers(user, tenant)["Authorization"].removeprefix("Bearer ")
    response = await _post_mcp(door, token)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    grant = issue_grant(_user(tenant, user.id, "admin"), test_settings)
    assert (await _post_mcp(door, grant)).status_code == 200


async def test_expired_grant_401_at_mcp(
    door: ASGIApp, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("admin@acme.example", tenant=tenant, role="admin")
    assert test_settings.assistant_grant_seconds == 120

    class _Earlier(datetime):
        @classmethod
        def now(cls, tz: object = None) -> "_Earlier":  # type: ignore[override]
            real = datetime.now(UTC) - timedelta(seconds=121)
            return cls.fromtimestamp(real.timestamp(), UTC)

    monkeypatch.setattr(grant_module, "datetime", _Earlier)
    stale = issue_grant(_user(tenant, user.id, "admin"), test_settings)
    monkeypatch.undo()
    assert decode_grant(stale, test_settings) is None
    response = await _post_mcp(door, stale)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


async def test_grant_for_service_principal_raises(test_settings: Settings) -> None:
    tenant = await make_tenant("acme")
    row, _ = await make_service_key(tenant, scopes=("mcp:use", "hierarchy:read"))
    service = Principal(
        kind="service",
        id=row.id,
        tenant_id=tenant.id,
        scopes=frozenset({"mcp:use", "hierarchy:read"}),
        platform_admin=False,
    )
    with pytest.raises(ValueError):
        issue_grant(service, test_settings)
    no_tenant = Principal(
        kind="user",
        id=uuid.uuid4(),
        tenant_id=None,
        scopes=ROLE_SCOPES["admin"],
        platform_admin=True,
    )
    with pytest.raises(ValueError):
        issue_grant(no_tenant, test_settings)


async def test_grant_calls_count_against_mcp_rate_limit_under_user_id(
    door: ASGIApp, owner_conn: AsyncConnection, test_settings: Settings
) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    grant = issue_grant(_user(tenant, user.id, "viewer"), test_settings)
    async with mcp_session(door, grant) as session:
        await session.list_tools()
    counted = (
        await owner_conn.execute(
            text(
                "select coalesce(sum(count), 0) from rate_counters "
                "where tenant_id = :t and principal_id = :p and purpose = 'mcp'"
            ),
            {"t": tenant.id, "p": user.id},
        )
    ).scalar_one()
    assert counted >= 2  # initialize and tools/list at least
    # Fill this minute and the next, so a minute boundary mid-test changes nothing.
    await owner_conn.execute(
        text(
            "insert into rate_counters (tenant_id, principal_id, purpose, minute, count) "
            "select :t, :p, 'mcp', date_trunc('minute', now()) + m * interval '1 minute', 120 "
            "from generate_series(0, 1) m "
            "on conflict (tenant_id, principal_id, purpose, minute) do update set count = 120"
        ),
        {"t": tenant.id, "p": user.id},
    )
    over = await _post_mcp(door, grant)
    assert over.status_code == 429
    assert 1 <= int(over.headers["Retry-After"]) <= 60


async def test_reduced_grant_calling_list_alarms_directly_is_scope_denied(
    door: ASGIApp, test_settings: Settings
) -> None:
    tenant = await make_tenant("acme")
    user = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    reduced = Principal(
        kind="user",
        id=user.id,
        tenant_id=tenant.id,
        scopes=frozenset({"hierarchy:read", "telemetry:read"}),
        platform_admin=False,
    )
    grant = issue_grant(reduced, test_settings)
    # Straight to the server, past any client-side tool list.
    async with mcp_session(door, grant) as session:
        refused = await session.call_tool("list_alarms", {})
    assert refused.isError is True
    assert "alarms:read" in text_of(refused)
