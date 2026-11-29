"""Whole-API isolation checks: every route is guarded, every tenant table is forced, no leaks."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx
import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import RouteContext, iter_route_contexts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel import ratelimit as rate_counters
from sentrel.alarms.store import raise_or_touch
from sentrel.blobs import ratelimit
from sentrel.control.models import Command, ControlProfile, SiteWriteLockEvent, ZoneSchedule
from sentrel.db.session import tenant_session
from sentrel.events.ingest import EventIn, ingest_events
from sentrel.identity.principal import ROLE_SCOPES
from sentrel.telemetry.receptions import Reception, record_reception
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_integration,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"
LOGIN = f"{API}/auth/login"
ME = f"{API}/auth/me"
# Needs a credential and no scope, like /auth/me: it swaps a user's own token.
SWITCH = f"{API}/auth/switch"

# Every router mounted under /api/v1 must show up in the sweep.
EXPECTED_PREFIXES = (
    ME,
    f"{API}/service-principals",
    f"{API}/tenants",
    f"{API}/members",
    f"{API}/sites",
    f"{API}/sites/{{site_id}}/zones",
    f"{API}/zones/{{zone_id}}",
    f"{API}/device-types",
    f"{API}/sites/{{site_id}}/gateways",
    f"{API}/gateways/{{gateway_id}}",
    f"{API}/devices",
    f"{API}/telemetry",
    f"{API}/alarms",
    f"{API}/vendors",
    f"{API}/integrations",
    f"{API}/devices/{{device_id}}/commands",
    f"{API}/commands",
    f"{API}/control-profiles",
    f"{API}/zone-schedules",
    f"{API}/devices/{{device_id}}/uploads",
)


def _api_routes(app: ASGIApp) -> list[RouteContext]:
    """Every /api/v1 operation except login. Routers are included lazily, so flatten them."""
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    # Routes without a ``dependant`` are excluded on purpose: they are the public docs and
    # openapi routes, not API operations.
    return [
        r
        for r in iter_route_contexts(inner.routes)
        if r.path is not None
        and r.path.startswith(API)
        and r.path != LOGIN
        and r.methods
        and hasattr(r, "dependant")
    ]


def _walk(dependant: Dependant) -> Iterator[Dependant]:
    for dep in dependant.dependencies:
        yield dep
        yield from _walk(dep)


def _url(path: str) -> str:
    out = path
    while "{" in out:
        start, end = out.index("{"), out.index("}")
        out = out[:start] + str(uuid.uuid4()) + out[end + 1 :]
    return out


async def test_every_route_requires_authentication(app: ASGIApp, client: httpx.AsyncClient) -> None:
    routes = _api_routes(app)
    paths = {route.path or "" for route in routes}
    for prefix in EXPECTED_PREFIXES:
        assert any(p.startswith(prefix) for p in paths), f"no swept route under {prefix}"
    for route in routes:
        for method in sorted(route.methods or ()):
            response = await client.request(method, _url(route.path or ""))
            assert response.status_code == 401, f"{method} {route.path} -> {response.status_code}"
            assert response.json()["error"]["code"] == "unauthenticated"


async def test_every_api_route_declares_a_scope(app: ASGIApp) -> None:
    routes = _api_routes(app)
    assert routes, "no API routes found to check"
    for route in routes:
        if route.path in (ME, SWITCH):
            continue
        scopes = [getattr(dep.call, "__sentrel_scope__", None) for dep in _walk(route.dependant)]
        assert any(scopes), f"{sorted(route.methods or ())} {route.path} declares no scope"


async def test_every_tenant_scoped_table_has_forced_rls(owner_conn: AsyncConnection) -> None:
    tables = set(
        (
            await owner_conn.scalars(
                text(
                    "select distinct table_name from information_schema.columns "
                    "where table_schema = 'public' and column_name = 'tenant_id'"
                )
            )
        ).all()
    ) | {"tenants"}
    assert {"sites", "zones", "memberships", "service_principals", "receptions", "alarms"} <= tables
    assert "vendor_integrations" in tables
    assert "site_write_lock_events" in tables
    assert "commands" in tables
    assert {"control_profiles", "zone_schedules"} <= tables
    assert "upload_mints" in tables
    assert "rate_counters" in tables
    assert "events" in tables
    for table in sorted(tables):
        row = (
            await owner_conn.execute(
                text(
                    "select c.relrowsecurity, c.relforcerowsecurity, "
                    "(select count(*) from pg_policy p where p.polrelid = c.oid) "
                    "from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = 'public' and c.relname = :t"
                ),
                {"t": table},
            )
        ).one()
        assert row[0], f"{table}: row level security not enabled"
        assert row[1], f"{table}: row level security not forced"
        assert row[2] >= 1, f"{table}: no policy"


@pytest.mark.parametrize(
    "table",
    [
        "service_principals",
        "sites",
        "zones",
        "memberships",
        "receptions",
        "alarms",
        "vendor_integrations",
        "site_write_lock_events",
        "commands",
        "control_profiles",
        "zone_schedules",
        "upload_mints",
        "rate_counters",
        "events",
    ],
)
async def test_app_role_sees_only_its_own_tenants_rows(table: str) -> None:
    a = await make_tenant("acme")
    b = await make_tenant("borealis")
    for tenant in (a, b):
        site = await make_site(tenant)
        await make_zone(site)
        await make_service_key(tenant)
        await make_user(f"admin@{tenant.slug}.example", tenant=tenant)
        await make_integration(tenant)
        async with tenant_session(tenant.id) as s:
            s.add(
                SiteWriteLockEvent(
                    tenant_id=tenant.id,
                    site_id=site.id,
                    locked_before=True,
                    locked_after=False,
                    changed_by_user_id=uuid.uuid4(),
                )
            )
        gateway = await make_gateway(site)
        device = await make_device(
            await make_zone(site, "Chiller"), await make_device_type(tenant), gateway=gateway
        )
        async with tenant_session(tenant.id) as s:
            s.add(
                Command(
                    tenant_id=tenant.id,
                    device_id=device.id,
                    site_id=site.id,
                    name="start_defrost",
                    params={},
                    transport="broker",
                    status="pending",
                    issued_by_user_id=uuid.uuid4(),
                    created_at=datetime.now(UTC),
                )
            )
            profile = ControlProfile(
                tenant_id=tenant.id,
                name="Night mode",
                device_type_id=device.device_type_id,
                steps=[],
            )
            s.add(profile)
            await s.flush()
            s.add(ZoneSchedule(tenant_id=tenant.id, zone_id=device.zone_id, profile_id=profile.id))
            await ratelimit.take(s, tenant.id, device.id, datetime.now(UTC))
            await rate_counters.take(s, tenant.id, uuid.uuid4(), "mcp", datetime.now(UTC), limit=1)
            await ingest_events(
                s,
                tenant.id,
                device.id,
                site.id,
                [EventIn("door", datetime.now(UTC), {})],
                source="rest",
                now=datetime.now(UTC),
                strict=True,
            )
            await raise_or_touch(
                s,
                tenant_id=tenant.id,
                device_id=device.id,
                rule_key="threshold:too_warm",
                kind="threshold",
                severity="major",
                condition="air.temperature > 8",
                value=9.0,
                now=datetime.now(UTC),
            )
            await record_reception(
                s,
                tenant_id=tenant.id,
                reception=Reception(
                    gateway_id=gateway.id,
                    received_at=datetime.now(UTC),
                    message_id="m-1",
                    device_id=None,
                    external_id="dev-1",
                    payload_sha256=bytes(32),
                    payload_size=0,
                    outcome="stored",
                ),
            )
    async with tenant_session(a.id) as s:
        rows = (await s.execute(text(f"select tenant_id from {table}"))).scalars().all()  # noqa: S608
    assert rows, f"{table}: expected tenant A's own row"
    assert set(rows) == {a.id}


def _history(device_id: uuid.UUID) -> str:
    start = quote((datetime.now(UTC) - timedelta(days=1)).isoformat(), safe="")
    return f"{API}/devices/{device_id}/telemetry?key=air.temperature&from={start}"


async def test_deleted_tenant_is_unreachable_at_every_level(client: httpx.AsyncClient) -> None:
    root = await make_user("root@platform.example", platform_admin=True)
    tenant_b = await make_tenant("borealis")
    admin_b = await make_user("admin@borealis.example", tenant=tenant_b)
    site = await make_site(tenant_b)
    zone = await make_zone(site)
    device_type = await make_device_type(tenant_b)
    gateway = await make_gateway(site, hardware_id="gw-1")
    device = await make_device(zone, device_type, gateway=gateway)
    _, key = await make_service_key(tenant_b, scopes=("hierarchy:read", "telemetry:read"))
    _, write_key = await make_service_key(tenant_b, scopes=("telemetry:write",), name="writer")
    integration = await make_integration(tenant_b)
    headers_b = auth_headers(admin_b, tenant_b)

    paths = [
        f"{API}/sites",
        f"{API}/sites/{site.id}/zones",
        f"{API}/zones/{zone.id}",
        f"{API}/members",
        f"{API}/service-principals",
        f"{API}/integrations",
        f"{API}/integrations/{integration.id}",
    ]
    catalogue_paths = [
        f"{API}/device-types",
        f"{API}/device-types/{device_type.id}",
        f"{API}/sites/{site.id}/gateways",
        f"{API}/gateways/{gateway.id}",
        f"{API}/devices",
        f"{API}/devices/{device.id}",
        f"{API}/devices/{device.id}/telemetry/latest",
        _history(device.id),
        f"{API}/telemetry/latest?deviceId={device.id}",
        f"{API}/gateways/{gateway.id}/receptions",
    ]
    for path in paths + catalogue_paths:  # reachable before
        assert (await client.get(path, headers=headers_b)).status_code == 200, path
    key_headers = {"Authorization": f"Bearer {key}"}
    write_headers = {"Authorization": f"Bearer {write_key}"}
    ingest = f"{API}/devices/{device.id}/telemetry"
    now = datetime.now(UTC).isoformat()
    body = {"samples": [{"ts": now, "readings": {"door.open": True}}]}
    # the key's scopes reach these while the tenant is live
    for path in paths[:3] + catalogue_paths:
        assert (await client.get(path, headers=key_headers)).status_code == 200, path
    before = await client.post(ingest, json=body, headers=write_headers)
    assert before.status_code == 200, before.text
    assert before.json()["accepted"] == 1

    deleted = await client.delete(f"{API}/tenants/{tenant_b.id}", headers=auth_headers(root))
    assert deleted.status_code == 204

    for path in paths + catalogue_paths:
        for headers in (headers_b, key_headers):
            response = await client.get(path, headers=headers)
            assert response.status_code == 401, f"{path} -> {response.status_code}"
            assert response.json()["error"]["code"] == "unauthenticated"
    response = await client.post(ingest, json=body, headers=write_headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


async def test_zones_of_a_deleted_site_are_not_found(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant = await make_tenant("acme")
    admin = await make_user("admin@acme.example", tenant=tenant)
    site = await make_site(tenant)
    zone = await make_zone(site)
    headers = auth_headers(admin, tenant)
    url = f"{API}/zones/{zone.id}"
    assert (await client.get(url, headers=headers)).status_code == 200

    await owner_conn.execute(
        text("update sites set deleted_at = now() where id = :id"), {"id": site.id}
    )
    zone_deleted = (
        await owner_conn.execute(
            text("select deleted_at from zones where id = :id"), {"id": zone.id}
        )
    ).scalar_one()
    assert zone_deleted is None  # only the site is deleted

    assert (await client.get(url, headers=headers)).status_code == 404
    assert (await client.patch(url, json={"name": "Renamed"}, headers=headers)).status_code == 404
    assert (await client.delete(url, headers=headers)).status_code == 404


async def test_tenant_a_admin_sees_no_trace_of_tenant_b(client: httpx.AsyncClient) -> None:
    a = await make_tenant("acme-cold", "Acme Cold")
    b = await make_tenant("borealis-frozen", "Borealis Frozen")
    admin_a = await make_user("admin@acme-cold.example", tenant=a)
    await make_user("viewer@acme-cold.example", tenant=a, role="viewer")
    admin_b = await make_user("admin@borealis-frozen.example", tenant=b)
    await make_user("viewer@borealis-frozen.example", tenant=b, role="viewer")
    site_a = await make_site(a, "depot-north", "Depot North")
    site_b = await make_site(b, "depot-harbour", "Depot Harbour")
    await make_zone(site_a, "Freezer Alpha")
    zone_b = await make_zone(site_b, "Freezer Omega")
    principal_b, _ = await make_service_key(b, name="borealis-gateway")
    await make_service_key(a, name="acme-gateway")
    type_a = await make_device_type(a, "Probe Alpha")
    type_b = await make_device_type(b, "Probe Omega")
    gateway_a = await make_gateway(site_a, "Hub Alpha", hardware_id="hub-alpha")
    gateway_b = await make_gateway(site_b, "Hub Omega", hardware_id="hub-omega")
    zone_a = await make_zone(site_a, "Freezer Alpha Two")
    device_a = await make_device(zone_a, type_a, "dev-alpha", "Sensor Alpha", gateway_a)
    device_b = await make_device(zone_b, type_b, "dev-omega", "Sensor Omega", gateway_b)

    async with tenant_session(b.id) as sess:
        await raise_or_touch(
            sess,
            tenant_id=b.id,
            device_id=device_b.id,
            rule_key="threshold:too_warm",
            kind="threshold",
            severity="major",
            condition="air.temperature > 8",
            value=9.0,
            now=datetime.now(UTC),
        )
    alarm_b = (await client.get(f"{API}/alarms", headers=auth_headers(admin_b, b))).json()["items"][
        0
    ]["id"]

    headers = auth_headers(admin_a, a)
    bodies = []
    for path in (
        f"{API}/sites",
        f"{API}/sites/{site_a.id}/zones",
        f"{API}/members",
        f"{API}/service-principals",
        f"{API}/device-types",
        f"{API}/sites/{site_a.id}/gateways",
        f"{API}/devices",
        f"{API}/devices/{device_a.id}/telemetry/latest",
        f"{API}/alarms?status=active&status=acknowledged&status=shelved&status=cleared",
        f"{API}/alarms/summary",
    ):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, path
        bodies.append(response.text)
    assert "Freezer Alpha" in bodies[1]
    assert "admin@acme-cold.example" in bodies[2]
    assert "Probe Alpha" in bodies[4]
    assert "hub-alpha" in bodies[5]
    assert "dev-alpha" in bodies[6]
    assert "air.temperature" in bodies[7]

    forbidden = [
        alarm_b,
        str(b.id),
        str(site_b.id),
        str(zone_b.id),
        str(admin_b.id),
        str(principal_b.id),
        "borealis",
        "Borealis",
        "depot-harbour",
        "Depot Harbour",
        "Freezer Omega",
        str(type_b.id),
        str(gateway_b.id),
        str(device_b.id),
        "Probe Omega",
        "hub-omega",
        "Hub Omega",
        "dev-omega",
        "Sensor Omega",
    ]
    for body in bodies:
        for needle in forbidden:
            assert needle not in body, needle

    for path in (
        f"{API}/sites/{site_b.id}",
        f"{API}/sites/{site_b.id}/zones",
        f"{API}/zones/{zone_b.id}",
        f"{API}/sites/{site_b.id}/gateways",
        f"{API}/gateways/{gateway_b.id}",
        f"{API}/device-types/{type_b.id}",
        f"{API}/devices/{device_b.id}",
        f"{API}/devices/{device_b.id}/telemetry/latest",
        _history(device_b.id),
        f"{API}/gateways/{gateway_b.id}/receptions",
        f"{API}/alarms/{alarm_b}",
    ):
        assert (await client.get(path, headers=headers)).status_code == 404, path
    bulk = await client.get(f"{API}/telemetry/latest?deviceId={device_b.id}", headers=headers)
    assert bulk.status_code == 200
    assert bulk.json() == {"items": [], "missing": [str(device_b.id)]}


# Non-GET routes a viewer may call: they need only read scopes. Asking the assistant is a POST
# that reads (its tools hold the caller's read scopes); it writes nothing but its rate counter.
VIEWER_MAY_POST = {("POST", f"{API}/assistant/ask"), ("POST", SWITCH)}


def _declared_scopes(route: RouteContext) -> set[str]:
    out: set[str] = set()
    for dep in _walk(route.dependant):
        scope = getattr(dep.call, "__sentrel_scope__", None)
        if scope is not None:
            out.update(scope.split("|"))
    return out


async def test_viewer_cannot_write_or_change_integrations(
    app: ASGIApp, client: httpx.AsyncClient
) -> None:
    """Every non-GET API route, read from the app itself, refuses a viewer with 403."""
    tenant = await make_tenant("acme")
    viewer = await make_user("viewer@acme.example", tenant=tenant, role="viewer")
    headers = auth_headers(viewer, tenant)
    read_only: set[tuple[str, str]] = set()
    swept = 0
    for route in _api_routes(app):
        for method in sorted((route.methods or set()) - {"GET", "HEAD"}):
            if (method, route.path) in VIEWER_MAY_POST:
                read_only.add((method, route.path or ""))
                continue
            assert not _declared_scopes(route) <= ROLE_SCOPES["viewer"], (method, route.path)
            url = _url(route.path or "")
            response = await client.request(method, url, json={}, headers=headers)
            assert response.status_code == 403, f"{method} {route.path} -> {response.status_code}"
            assert response.json()["error"]["code"] == "forbidden"
            swept += 1
    assert read_only == VIEWER_MAY_POST
    assert swept >= 40
    # A real integration: the viewer can't change its base URL, and it stays as it was.
    integration = await make_integration(tenant)
    url = f"{API}/integrations/{integration.id}"
    patch = await client.patch(url, json={"baseUrl": "http://api:8000/"}, headers=headers)
    assert patch.status_code == 403
    after = await client.get(url, headers=headers)
    assert after.status_code == 200
    assert after.json()["baseUrl"] == integration.base_url
