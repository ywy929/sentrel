import asyncio
import json
import uuid
from collections.abc import Iterator, Sequence
from datetime import datetime

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import ASGIApp

from sentrel.db.session import tenant_session
from sentrel.tenancy.models import Tenant
from sentrel.vendors import base
from sentrel.vendors.base import Capabilities, Snapshot, VendorAdapter, register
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
INTEGRATIONS = f"{API}/integrations"
VALID = {
    "vendor": "dummy",
    "name": "Cloud A",
    "baseUrl": "https://api.example.test/v1",
    "credentialRef": "DUMMY_KEY",
}


class DummyAdapter(VendorAdapter):
    slug = "dummy"
    display_name = "Dummy Cloud"
    channel_keys = ("air.temperature", "air.humidity")

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(filters_by_time=True, pull_margin_seconds=900)

    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]:
        return []


@pytest.fixture(autouse=True)
def dummy_vendor() -> Iterator[None]:
    register(DummyAdapter)
    yield
    base._REGISTRY.pop("dummy", None)


async def _headers(tenant: Tenant, role: str = "admin") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def test_vendor_catalog_lists_registered(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme, "viewer")
    response = await client.get(f"{API}/vendors", headers=h)
    assert response.status_code == 200
    # Other adapters register themselves on import, so look only at the dummy one.
    assert [v for v in response.json() if v["slug"] == "dummy"] == [
        {
            "slug": "dummy",
            "displayName": "Dummy Cloud",
            "channelKeys": ["air.temperature", "air.humidity"],
            "capabilities": {
                "filtersByTime": True,
                "pullMarginSeconds": 900,
                "commands": False,
                "events": False,
            },
        }
    ]
    by_slug = {v["slug"]: v["capabilities"]["commands"] for v in response.json()}
    assert by_slug["chillnet"] is True
    assert by_slug["polarbase"] is False
    events = {v["slug"]: v["capabilities"]["events"] for v in response.json()}
    assert events["chillnet"] is True
    assert events["polarbase"] is False


async def test_integration_crud_admin_only(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    admin = await _headers(acme, "admin")
    created = await client.post(INTEGRATIONS, json=VALID, headers=admin)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["pullIntervalSeconds"] == 300
    assert body["enabled"] is True
    assert body["status"] == "ok"
    assert body["consecutiveAuthFailures"] == 0
    assert body["lastRunAt"] is None
    url = f"{INTEGRATIONS}/{body['id']}"

    for role in ("viewer", "operator"):
        h = await _headers(acme, role)
        assert (await client.post(INTEGRATIONS, json=VALID, headers=h)).status_code == 403
        assert (await client.patch(url, json={"name": "X"}, headers=h)).status_code == 403
        assert (await client.delete(url, headers=h)).status_code == 403
        assert (await client.get(url, headers=h)).status_code == 200
        assert (await client.get(INTEGRATIONS, headers=h)).json()["items"][0]["id"] == body["id"]

    patched = await client.patch(url, json={"name": " Renamed ", "enabled": False}, headers=admin)
    assert patched.status_code == 200
    assert patched.json()["name"] == "Renamed"
    assert patched.json()["enabled"] is False
    assert (await client.delete(url, headers=admin)).status_code == 204
    assert (await client.get(url, headers=admin)).status_code == 404
    assert (await client.get(INTEGRATIONS, headers=admin)).json()["items"] == []

    # a service key cannot hold the scope, and cannot be given it
    _, key = await make_service_key(acme, scopes=("hierarchy:read", "hierarchy:write"))
    key_headers = {"Authorization": f"Bearer {key}"}
    assert (await client.post(INTEGRATIONS, json=VALID, headers=key_headers)).status_code == 403
    r = await client.post(
        f"{API}/service-principals",
        json={"name": "k", "scopes": ["integrations:manage"]},
        headers=admin,
    )
    assert r.status_code == 422


async def test_duplicate_name_is_409(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    assert (await client.post(INTEGRATIONS, json=VALID, headers=h)).status_code == 201
    r = await client.post(INTEGRATIONS, json={**VALID, "name": "cloud a"}, headers=h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "name_taken"


async def test_integration_never_returns_secret_and_reports_presence(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = await client.post(INTEGRATIONS, json=VALID, headers=h)
    assert created.json()["credentialRef"] == "DUMMY_KEY"
    assert created.json()["credentialPresent"] is False
    monkeypatch.setenv("SENTREL_VENDOR_SECRET_DUMMY_KEY", "s3cr3t-value")
    got = await client.get(f"{INTEGRATIONS}/{created.json()['id']}", headers=h)
    assert got.json()["credentialPresent"] is True
    assert "s3cr3t-value" not in got.text
    listed = await client.get(INTEGRATIONS, headers=h)
    assert "s3cr3t-value" not in listed.text
    monkeypatch.setenv("SENTREL_VENDOR_SECRET_DUMMY_KEY", "")
    got = await client.get(f"{INTEGRATIONS}/{created.json()['id']}", headers=h)
    assert got.json()["credentialPresent"] is False
    none_ref = await client.post(
        INTEGRATIONS, json={**VALID, "name": "No ref", "credentialRef": None}, headers=h
    )
    assert none_ref.json()["credentialPresent"] is False


async def test_integration_rejects_unknown_vendor_bad_ref_bad_url_interval_bounds(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    bad_bodies = [
        {"vendor": "nope"},
        {"credentialRef": "lower"},
        {"credentialRef": "A"},
        {"credentialRef": "1ABC"},
        {"credentialRef": "A" * 65},
        {"baseUrl": "ftp://example.test"},
        {"baseUrl": "not a url"},
        {"baseUrl": "HTTPS://x.test"},
        {"baseUrl": "Https://x.test"},
        {"baseUrl": "http:example.test"},
        {"baseUrl": "https:/x.test"},
        {"baseUrl": "https://x.test/a b"},
        {"baseUrl": "https://x.test/\u0000a"},
        {"baseUrl": "https:\\x.test"},
        {"baseUrl": "https://x.test/a	b"},
        {"baseUrl": "https://example.test/" + "a" * 300},
        {"baseUrl": "https://user:pw@example.test/"},
        {"baseUrl": "https://x.test/v1?key=abc"},
        {"baseUrl": "https://x.test/v1?"},
        {"baseUrl": "https://x.test/v1#top"},
        {"baseUrl": "https://x.test/#"},
        {"pullIntervalSeconds": 59},
        {"pullIntervalSeconds": 3601},
        {"name": ""},
        {"name": "bad\u0000name"},
    ]
    for override in bad_bodies:
        r = await client.post(INTEGRATIONS, json={**VALID, **override}, headers=h)
        assert r.status_code == 422, override
    for ok in (60, 3600):
        r = await client.post(
            INTEGRATIONS, json={**VALID, "name": f"I{ok}", "pullIntervalSeconds": ok}, headers=h
        )
        assert r.status_code == 201, ok
    assert r.json()["pullIntervalSeconds"] == 3600
    patch_url = f"{INTEGRATIONS}/{r.json()['id']}"
    for bad in (
        {"baseUrl": "gopher://x"},
        {"baseUrl": "https://x.test/\u0000a"},
        {"baseUrl": "https://x.test/v1?key=abc"},
        {"baseUrl": "https://x.test/v1#top"},
        {"pullIntervalSeconds": 5},
        {"credentialRef": "x"},
    ):
        assert (await client.patch(patch_url, json=bad, headers=h)).status_code == 422, bad


async def test_integration_vendor_immutable(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = (await client.post(INTEGRATIONS, json=VALID, headers=h)).json()
    url = f"{INTEGRATIONS}/{created['id']}"
    for bad in ({"vendor": "dummy"}, {"vendor": "other"}, {}, {"name": None}):
        assert (await client.patch(url, json=bad, headers=h)).status_code == 422, bad
    assert (await client.get(url, headers=h)).json()["vendor"] == "dummy"


async def test_patch_resets_auth_status(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = (await client.post(INTEGRATIONS, json=VALID, headers=h)).json()
    url = f"{INTEGRATIONS}/{created['id']}"
    await owner_conn.execute(
        text(
            "update vendor_integrations set status = 'auth_failed', "
            "consecutive_auth_failures = 3 where id = :id"
        ),
        {"id": uuid.UUID(created["id"])},
    )
    got = (await client.get(url, headers=h)).json()
    assert (got["status"], got["consecutiveAuthFailures"]) == ("auth_failed", 3)
    patched = (await client.patch(url, json={"enabled": True}, headers=h)).json()
    assert (patched["status"], patched["consecutiveAuthFailures"]) == ("ok", 0)


async def test_patch_locks_the_integration_row(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    """PATCH reads the integration FOR UPDATE, so a pull's auth-failure UPDATE cannot commit
    between its read and its write and leave the row ``auth_failed`` with a count of 0.

    The proof is a holder of FOR KEY SHARE on the row: it conflicts with FOR UPDATE, but not
    with a plain read nor with the PATCH's own (non-key) UPDATE, so PATCH waits for it only if
    it takes the lock. Ordering comes from ``pg_blocking_pids``, never from sleeps.
    """
    acme = await make_tenant("acme")
    h = await _headers(acme)
    created = (await client.post(INTEGRATIONS, json=VALID, headers=h)).json()
    url = f"{INTEGRATIONS}/{created['id']}"
    request: asyncio.Task[httpx.Response] | None = None
    try:
        async with tenant_session(acme.id) as holder:
            await holder.execute(
                text("select id from vendor_integrations where id = :id for key share"),
                {"id": uuid.UUID(created["id"])},
            )
            holder_pid = await holder.scalar(text("select pg_backend_pid()"))
            request = asyncio.create_task(
                client.patch(url, json={"pullIntervalSeconds": 600}, headers=h)
            )
            async with asyncio.timeout(10):
                while not await owner_conn.scalar(
                    text(
                        "select exists(select 1 from pg_stat_activity "
                        "where :holder = any(pg_blocking_pids(pid)))"
                    ),
                    {"holder": holder_pid},
                ):
                    assert not request.done(), "PATCH did not wait for the row lock"
                    await asyncio.sleep(0.01)
            # The holder commits on leaving this block.
        response = await asyncio.wait_for(request, timeout=10)
    finally:
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
    assert response.status_code == 200, response.text
    assert response.json()["pullIntervalSeconds"] == 600


async def test_delete_in_use_409(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    integration = await make_integration(acme)
    site = await make_site(acme)
    gateway = await make_gateway(site, kind="vendor_cloud", integration=integration)
    url = f"{INTEGRATIONS}/{integration.id}"
    r = await client.delete(url, headers=h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "integration_in_use"
    assert (await client.delete(f"{API}/gateways/{gateway.id}", headers=h)).status_code == 204
    assert (await client.delete(url, headers=h)).status_code == 204


async def test_vendor_gateway_requires_integration(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site = await make_site(acme)
    url = f"{API}/sites/{site.id}/gateways"
    missing = await client.post(url, json={"kind": "vendor_cloud", "name": "V"}, headers=h)
    assert missing.status_code == 422
    integration = await make_integration(acme)
    physical = await client.post(
        url, json={"kind": "physical", "name": "P", "integrationId": str(integration.id)}, headers=h
    )
    assert physical.status_code == 422
    ok = await client.post(
        url,
        json={"kind": "vendor_cloud", "name": "V", "integrationId": str(integration.id)},
        headers=h,
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["integrationId"] == str(integration.id)
    assert ok.json()["transport"] == "vendor_api"
    unknown = await client.post(
        url,
        json={"kind": "vendor_cloud", "name": "V2", "integrationId": str(uuid.uuid4())},
        headers=h,
    )
    assert unknown.status_code == 404
    await client.delete(f"{API}/gateways/{ok.json()['id']}", headers=h)
    assert (await client.delete(f"{INTEGRATIONS}/{integration.id}", headers=h)).status_code == 204
    gone = await client.post(
        url,
        json={"kind": "vendor_cloud", "name": "V3", "integrationId": str(integration.id)},
        headers=h,
    )
    assert gone.status_code == 404


async def test_cross_tenant_integration_404(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient, tenant_b: Tenant
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    foreign = await make_integration(tenant_b, name="Theirs")
    site = await make_site(acme)
    r = await client.post(
        f"{API}/sites/{site.id}/gateways",
        json={"kind": "vendor_cloud", "name": "V", "integrationId": str(foreign.id)},
        headers=h,
    )
    assert r.status_code == 404
    url = f"{INTEGRATIONS}/{foreign.id}"
    assert (await client.get(url, headers=h)).status_code == 404
    assert (await client.patch(url, json={"name": "X"}, headers=h)).status_code == 404
    assert (await client.delete(url, headers=h)).status_code == 404
    assert (await client_b.get(url)).status_code == 200


async def test_gateway_out_has_pull_markers_only_for_vendor_gateways(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    site = await make_site(acme)
    physical = await make_gateway(site, "P")
    vendor = await make_gateway(site, "V", kind="vendor_cloud")
    plain = (await client.get(f"{API}/gateways/{physical.id}", headers=h)).json()
    assert plain["pull"] is None
    assert plain["integrationId"] is None
    body = (await client.get(f"{API}/gateways/{vendor.id}", headers=h)).json()
    assert body["integrationId"] == str(vendor.integration_id)
    assert body["pull"] == {
        "lastPulledAt": None,
        "lastAttemptAt": None,
        "consecutiveFailures": 0,
        "lastError": None,
    }
    error = {"class": "transient", "message": "m", "at": "t"}
    await owner_conn.execute(
        text(
            "update gateways set last_pulled_at = '2026-01-01T00:00:00Z', "
            "last_pull_attempt_at = '2026-01-01T00:05:00Z', consecutive_pull_failures = 2, "
            "last_pull_error = cast(:err as jsonb) where id = :id"
        ),
        {"id": vendor.id, "err": json.dumps(error)},
    )
    pull = (await client.get(f"{API}/gateways/{vendor.id}", headers=h)).json()["pull"]
    assert pull["consecutiveFailures"] == 2
    assert pull["lastError"] == error
    assert pull["lastPulledAt"].startswith("2026-01-01T00:00:00")
    assert pull["lastAttemptAt"].startswith("2026-01-01T00:05:00")
    listed = (await client.get(f"{API}/sites/{site.id}/gateways", headers=h)).json()["items"]
    assert sorted(i["pull"] is None for i in listed) == [False, True]


async def test_feed_failure_alarm_kind_check(owner_conn: AsyncConnection) -> None:
    acme = await make_tenant("acme")
    site = await make_site(acme)
    gateway = await make_gateway(site)
    device = await make_device(await make_zone(site), await make_device_type(acme), gateway=gateway)

    async def insert(kind: str, rule_key: str, *, device_id: object, gateway_id: object) -> None:
        await owner_conn.execute(
            text(
                "insert into alarms (id, tenant_id, device_id, gateway_id, rule_key, kind, "
                "severity, raised_at, last_evaluated_at) values (:id, :t, :d, :g, :r, :k, "
                "'major', now(), now())"
            ),
            {
                "id": uuid.uuid4(),
                "t": acme.id,
                "d": device_id,
                "g": gateway_id,
                "r": rule_key,
                "k": kind,
            },
        )

    await insert("feed_failure", "feed_failure", device_id=None, gateway_id=gateway.id)
    with pytest.raises(IntegrityError, match="ck_alarms_rule_key_matches_kind"):
        await insert("feed_failure", "other", device_id=None, gateway_id=gateway.id)
    with pytest.raises(IntegrityError, match="ck_alarms_gateway_kinds_have_gateway"):
        await insert("feed_failure", "feed_failure", device_id=device.id, gateway_id=None)
    with pytest.raises(IntegrityError, match="ck_alarms_gateway_kinds_have_gateway"):
        await insert("gateway_silence", "gateway_silence", device_id=device.id, gateway_id=None)
    with pytest.raises(IntegrityError, match="ck_alarms_kind"):
        await insert("bogus", "bogus", device_id=None, gateway_id=gateway.id)


def test_valid_base_url_function_rejects_nul_and_backslash() -> None:
    from sentrel.vendors.routes import _valid_base_url

    for bad in ("https://x.test/\u0000a", "https:\\x.test", "HTTPS://x.test", "https://x.test/a b"):
        with pytest.raises(ValueError):
            _valid_base_url(bad)
    assert _valid_base_url(" https://x.test/a ") == "https://x.test/a"


@pytest.fixture
def allow_listed(app: ASGIApp, monkeypatch: pytest.MonkeyPatch) -> None:
    """The served app with a vendor host allow-list, as a public deploy has."""
    inner = app.app  # type: ignore[attr-defined]
    hosts = ["api.example.test", "Fakevendor-Quux"]
    settings = inner.state.settings.model_copy(update={"vendor_allowed_hosts": hosts})
    monkeypatch.setattr(inner.state, "settings", settings)


@pytest.mark.usefixtures("allow_listed")
async def test_allow_list_refuses_other_hosts_on_create_and_update(
    client: httpx.AsyncClient,
) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    blocked = (
        "http://api:8000/",
        "http://db:5432",
        "https://api.example.test.evil.test/",
        "https://api.example.test./",  # a trailing dot is another name, not the listed one
        "http://DB:5432/",  # uppercase and a port: still the unlisted host db
    )
    for url in blocked:
        r = await client.post(INTEGRATIONS, json={**VALID, "baseUrl": url}, headers=h)
        assert r.status_code == 422, url
        assert r.json()["error"]["details"]["errors"][0]["loc"] == ["body", "baseUrl"], url
    created = await client.post(INTEGRATIONS, json=VALID, headers=h)
    assert created.status_code == 201, created.text
    other = {**VALID, "name": "Cloud B", "baseUrl": "http://fakevendor-quux:9101"}
    assert (await client.post(INTEGRATIONS, json=other, headers=h)).status_code == 201
    url = f"{INTEGRATIONS}/{created.json()['id']}"
    for bad in blocked:
        r = await client.patch(url, json={"baseUrl": bad}, headers=h)
        assert r.status_code == 422, bad
        assert r.json()["error"]["details"]["errors"][0]["loc"] == ["body", "baseUrl"], bad
    assert (await client.get(url, headers=h)).json()["baseUrl"] == VALID["baseUrl"]
    for good in ("https://API.example.test/v2", "https://API.EXAMPLE.TEST:8443/v2"):
        ok = await client.patch(url, json={"baseUrl": good}, headers=h)
        assert ok.status_code == 200, (good, ok.text)
    # A PATCH that leaves baseUrl alone is not checked against the list.
    assert (await client.patch(url, json={"name": "Renamed"}, headers=h)).status_code == 200


async def test_no_allow_list_admits_any_host(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    h = await _headers(acme)
    r = await client.post(INTEGRATIONS, json={**VALID, "baseUrl": "http://db:5432"}, headers=h)
    assert r.status_code == 201, r.text
