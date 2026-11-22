"""Broker credentials for gateways, the broker's authentication route, internal callers."""

import itertools
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from sentrel.broker.credentials import issue_secret, secret_matches
from sentrel.broker.topics import (
    COMMANDER_CLIENT_PREFIX,
    COMMANDER_USERNAME,
    DOWNLINK_FILTER,
    FORWARDER_CLIENT_PREFIX,
    FORWARDER_USERNAME,
    SHARED_UPLINK_FILTER,
    UPLINK_FILTER,
    downlink_topic,
    parse_downlink_topic,
    parse_uplink_topic,
    uplink_topic,
)
from sentrel.db.session import system_session
from sentrel.devices.models import Gateway
from sentrel.hierarchy.models import Site
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from tests.conftest import (
    TEST_BROKER_AUTH_SECRET,
    TEST_COMMANDER_SECRET,
    TEST_FORWARDER_SECRET,
    TEST_JWT_SECRET,
    TEST_SCHEDULER_SECRET,
    auth_headers,
)
from tests.factories import make_gateway, make_site, make_tenant, make_user

AUTH = "/internal/broker/authenticate"
BROKER_HEADERS = {"Authorization": f"Bearer {TEST_BROKER_AUTH_SECRET}"}
DENY = {"result": "deny", "is_superuser": False}


async def _issue(client: httpx.AsyncClient, gateway: Gateway, tenant: Tenant) -> str:
    admin = await make_user(f"a{uuid.uuid4().hex[:6]}@x.example", tenant=tenant, role="admin")
    response = await client.post(
        f"/api/v1/gateways/{gateway.id}/broker-credentials", headers=auth_headers(admin, tenant)
    )
    assert response.status_code == 201, response.text
    return str(response.json()["password"])


async def _authenticate(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.post(AUTH, json=body, headers=BROKER_HEADERS)


async def _gateway() -> tuple[Tenant, Site, Gateway]:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    return tenant, site, await make_gateway(site)


async def test_authenticate_allows_gateway(client: httpx.AsyncClient) -> None:
    tenant, _, gateway = await _gateway()
    password = await _issue(client, gateway, tenant)
    response = await _authenticate(
        client, username=str(gateway.id), password=password, clientid=str(gateway.id), extra="x"
    )
    assert response.status_code == 200
    assert response.json() == {"result": "allow", "is_superuser": False}


async def test_authenticate_allows_self_reporting_gateway(client: httpx.AsyncClient) -> None:
    tenant, site, _ = await _gateway()
    own = await make_gateway(site, name="Own", kind="self_reporting")
    password = await _issue(client, own, tenant)
    response = await _authenticate(
        client, username=str(own.id), password=password, clientid=str(own.id)
    )
    assert response.json()["result"] == "allow"


async def _soft_delete(model: Any, row_id: uuid.UUID) -> None:
    async with system_session() as s:
        await s.execute(
            update(model).where(model.id == row_id).values(deleted_at=datetime.now(UTC))
        )


@pytest.mark.parametrize(
    "case",
    [
        "wrong_password",
        "client_id_differs",
        "username_not_uuid",
        "unknown_gateway",
        "deleted_gateway",
        "deleted_site",
        "deleted_tenant",
        "never_had_secret",
        "empty_password",
        "vendor_gateway",
    ],
)
async def test_authenticate_denies(client: httpx.AsyncClient, case: str) -> None:
    tenant, site, gateway = await _gateway()
    password = await _issue(client, gateway, tenant)
    username, clientid = str(gateway.id), str(gateway.id)
    if case == "wrong_password":
        password = "gk_" + "x" * 43
    elif case == "client_id_differs":
        clientid = "other"
    elif case == "username_not_uuid":
        username = clientid = "not-a-uuid"
    elif case == "unknown_gateway":
        username = clientid = str(uuid.uuid4())
    elif case == "deleted_gateway":
        await _soft_delete(Gateway, gateway.id)
    elif case == "deleted_site":
        await _soft_delete(Site, site.id)
    elif case == "deleted_tenant":
        await _soft_delete(Tenant, tenant.id)
    elif case == "never_had_secret":
        fresh = await make_gateway(site, name="Fresh")
        username = clientid = str(fresh.id)
    elif case == "empty_password":
        password = ""
    elif case == "vendor_gateway":
        # A valid secret on it, so only the transport filter can deny it.
        vendor = await make_gateway(site, name="Cloud", kind="vendor_cloud")
        password, digest = issue_secret()
        async with system_session() as s:
            await s.execute(
                update(Gateway).where(Gateway.id == vendor.id).values(broker_secret_hash=digest)
            )
        username = clientid = str(vendor.id)
    response = await _authenticate(client, username=username, password=password, clientid=clientid)
    assert response.status_code == 200
    assert response.json() == DENY


async def test_authenticate_forwarder_allow_and_deny(client: httpx.AsyncClient) -> None:
    good = {
        "username": FORWARDER_USERNAME,
        "password": TEST_FORWARDER_SECRET,
        "clientid": FORWARDER_CLIENT_PREFIX + "1",
    }
    assert (await _authenticate(client, **good)).json()["result"] == "allow"
    assert (await _authenticate(client, **{**good, "password": "wrong"})).json() == DENY
    assert (await _authenticate(client, **{**good, "clientid": "intruder-1"})).json() == DENY


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-secret"},
        {"Authorization": f"Bearer {TEST_FORWARDER_SECRET}"},
        {"Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"},
        {"Authorization": f"Basic {TEST_BROKER_AUTH_SECRET}"},
        {"Authorization": f"Bearer  {TEST_BROKER_AUTH_SECRET}"},
    ],
)
async def test_internal_route_rejects_missing_or_wrong_bearer(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    body = {"username": "u", "password": "p", "clientid": "c"}
    response = await client.post(AUTH, json=body, headers=headers)
    assert response.status_code == 401
    assert response.json() == (await client.get("/api/v1/auth/me")).json()


async def test_broker_secret_is_not_an_api_credential(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/auth/me", headers=BROKER_HEADERS)
    assert response.status_code == 401


async def test_internal_routes_not_in_openapi(client: httpx.AsyncClient) -> None:
    paths = (await client.get("/api/v1/openapi.json")).json()["paths"]
    assert not [p for p in paths if p.startswith("/internal")]
    assert any(p.endswith("/broker-credentials") for p in paths)


def _settings(**overrides: str) -> Settings:
    values: dict[str, str] = {
        "env": "production",
        "jwt_secret": TEST_JWT_SECRET,
        "forwarder_secret": "f" * 40,
        "broker_auth_secret": "b" * 40,
        "scheduler_secret": "s" * 40,
        "commander_secret": "c" * 40,
        "blob_signing_secret": "l" * 40,
        "blob_store": "s3",
        "blob_bucket": "bkt",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


INTERNAL_SECRETS = (
    "forwarder_secret",
    "broker_auth_secret",
    "scheduler_secret",
    "commander_secret",
    "blob_signing_secret",
)


def test_settings_reject_weak_or_shared_internal_secrets_outside_local() -> None:
    _settings()
    local = Settings(_env_file=None)
    for name in INTERNAL_SECRETS:
        for weak in ("short", " " * 40, getattr(local, name)):
            with pytest.raises(ValueError, match=name):
                _settings(**{name: weak})
    assert local.api_url == "http://localhost:8000"
    assert local.broker_url == "mqtt://localhost:1883"
    assert local.dead_letter_path == "var/dead-letter.jsonl"


def test_parse_uplink_topic() -> None:
    gateway_id = uuid.uuid4()
    assert parse_uplink_topic(f"sentrel/gw/{gateway_id}/up/dev-1") == (gateway_id, "dev-1")
    assert uplink_topic(gateway_id, "dev-1") == f"sentrel/gw/{gateway_id}/up/dev-1"
    assert parse_uplink_topic(f"sentrel/gw/{gateway_id}/up") is None
    assert parse_uplink_topic(f"sentrel/gw/{gateway_id}/up/dev-1/extra") is None
    assert parse_uplink_topic("sentrel/gw/not-a-uuid/up/dev-1") is None
    assert parse_uplink_topic(f"sentrel/gw/{gateway_id}/up/dev+1") is None
    assert parse_uplink_topic(f"sentrel/gw/{gateway_id}/upp/dev-1") is None
    assert parse_uplink_topic(f"other/gw/{gateway_id}/up/dev-1") is None
    assert UPLINK_FILTER == "sentrel/gw/+/up/+"
    assert SHARED_UPLINK_FILTER == "$share/sentrel/sentrel/gw/+/up/+"


def test_issue_secret_and_match() -> None:
    secret, digest = issue_secret()
    assert secret.startswith("gk_") and len(secret) == 46
    assert secret_matches(secret, digest)
    assert not secret_matches(secret + "x", digest)
    assert not secret_matches(secret, None)


@pytest.mark.parametrize(("one", "other"), list(itertools.combinations(INTERNAL_SECRETS, 2)))
def test_settings_internal_secrets_must_all_differ(one: str, other: str) -> None:
    with pytest.raises(ValueError, match="must all differ"):
        _settings(**{one: _settings().model_dump()[other]})


def test_downlink_topic_round_trip() -> None:
    gateway_id = uuid.uuid4()
    topic = downlink_topic(gateway_id, "dev-1")
    assert topic == f"sentrel/gw/{gateway_id}/down/dev-1"
    assert parse_downlink_topic(topic) == (gateway_id, "dev-1")
    assert parse_uplink_topic(topic) is None
    assert parse_downlink_topic(uplink_topic(gateway_id, "dev-1")) is None
    assert parse_downlink_topic(f"sentrel/gw/{gateway_id}/down/dev+1") is None
    assert parse_downlink_topic("sentrel/gw/not-a-uuid/down/dev-1") is None
    assert DOWNLINK_FILTER == "sentrel/gw/+/down/+"


async def test_commander_auth_allow_and_deny(client: httpx.AsyncClient) -> None:
    good = COMMANDER_CLIENT_PREFIX + "abc"
    allowed = await _authenticate(
        client, username=COMMANDER_USERNAME, password=TEST_COMMANDER_SECRET, clientid=good
    )
    assert allowed.json() == {"result": "allow", "is_superuser": False}
    for password, clientid in (
        ("wrong-secret", good),
        (TEST_COMMANDER_SECRET, "other-abc"),
        (TEST_COMMANDER_SECRET, FORWARDER_CLIENT_PREFIX + "abc"),
        (TEST_FORWARDER_SECRET, good),  # the forwarder's secret does not open the commander
    ):
        denied = await _authenticate(
            client, username=COMMANDER_USERNAME, password=password, clientid=clientid
        )
        assert denied.json() == DENY, (password, clientid)
    # and the commander's secret does not open the forwarder
    swapped = await _authenticate(
        client,
        username=FORWARDER_USERNAME,
        password=TEST_COMMANDER_SECRET,
        clientid=FORWARDER_CLIENT_PREFIX + "abc",
    )
    assert swapped.json() == DENY
