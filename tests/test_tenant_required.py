"""A caller with no tenant: every route that acts in one answers ``tenant_required``.

Pins the status and the whole envelope for each route whose handler reads the tenant id,
so the way the handler gets that id can change without changing a response.
"""

import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp

from sentrel.errors import BadRequest
from sentrel.identity.deps import tenant_id_of
from sentrel.identity.principal import PLATFORM_SCOPE, Principal
from tests.conftest import auth_headers
from tests.factories import make_user

API = "/api/v1"
ID = uuid.uuid4()

ROUTES: list[tuple[str, str, Any]] = [
    ("POST", f"{API}/integrations", {"vendor": "x", "name": "x", "baseUrl": "https://x.test"}),
    ("POST", f"{API}/sites", {"slug": "s", "name": "S", "timezone": "UTC"}),
    ("POST", f"{API}/service-principals", {"name": "k", "scopes": ["hierarchy:read"]}),
    ("POST", f"{API}/members", {"email": "z@example.test", "role": "viewer"}),
    ("POST", f"{API}/devices/{ID}/uploads", {"contentType": "image/jpeg"}),
    ("GET", f"{API}/devices/{ID}/snapshot", None),
    ("GET", f"{API}/events/{ID}/blob", None),
    ("POST", f"{API}/devices/{ID}/events", {"events": []}),
    ("POST", f"{API}/device-types", {"name": "t"}),
    ("POST", f"{API}/devices/{ID}/commands", {"name": "c", "params": {}}),
    ("PUT", f"{API}/sites/{ID}/write-lock", {"locked": True}),
    ("POST", f"{API}/control-profiles", {"name": "p", "deviceTypeId": str(ID), "steps": []}),
    ("POST", f"{API}/zone-schedules", {"zoneId": str(ID), "profileId": str(ID)}),
]

TENANT_REQUIRED = {
    "error": {
        "code": "tenant_required",
        "message": (
            "This request acts inside a tenant; platform admins choose one with X-Sentrel-Tenant"
        ),
        "details": None,
    }
}

ASSISTANT_TENANT_REQUIRED = {
    "error": {
        "code": "tenant_required",
        "message": (
            "The assistant answers a signed-in user acting in a tenant; platform admins "
            "choose one with X-Sentrel-Tenant"
        ),
        "details": None,
    }
}


async def _send(
    client: httpx.AsyncClient, method: str, path: str, body: Any, headers: dict[str, str]
) -> httpx.Response:
    content = None if body is None else json.dumps(body)
    if content is not None:
        headers = {**headers, "content-type": "application/json"}
    return await client.request(method, path, content=content, headers=headers)


async def test_tenantless_platform_admin_gets_tenant_required_everywhere(
    client: httpx.AsyncClient,
) -> None:
    root = await make_user("root@platform.example", platform_admin=True)
    headers = auth_headers(root)
    seen = {}
    for method, path, body in ROUTES:
        r = await _send(client, method, path, body, headers)
        seen[f"{method} {path}"] = (r.status_code, r.json())
    assert seen == {f"{method} {path}": (400, TENANT_REQUIRED) for method, path, _ in ROUTES}


async def test_tenantless_platform_admin_asking_the_assistant(
    app: ASGIApp, client: httpx.AsyncClient
) -> None:
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    inner.state.model_factory = object()  # any factory: the refusal comes before it is used
    root = await make_user("root@platform.example", platform_admin=True)
    r = await _send(
        client,
        "POST",
        f"{API}/assistant/ask",
        {"messages": [{"role": "user", "text": "hello"}]},
        auth_headers(root),
    )
    assert (r.status_code, r.json()) == (400, ASSISTANT_TENANT_REQUIRED)


def _principal(tenant_id: uuid.UUID | None) -> Principal:
    return Principal(
        kind="user",
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        scopes=frozenset({PLATFORM_SCOPE}),
        platform_admin=True,
    )


def test_tenant_id_of_returns_the_tenant() -> None:
    tenant = uuid.uuid4()
    assert tenant_id_of(_principal(tenant)) == tenant


def test_tenant_id_of_raises_tenant_required() -> None:
    with pytest.raises(BadRequest) as caught:
        tenant_id_of(_principal(None))
    error = caught.value
    assert (error.status, error.code, error.message, error.details) == (
        400,
        TENANT_REQUIRED["error"]["code"],
        TENANT_REQUIRED["error"]["message"],
        None,
    )
