"""Device commands: the checks, the create -> send -> record flow, attribution and the reads.

Senders are injected through ``app.state.senders``; the ones here record what they are asked
to send. The vendor path, with the fake chillnet cloud, is in ``test_commands_vendor.py``.
"""

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette.types import ASGIApp

from sentrel.catalogue.models import DeviceType
from sentrel.control import commands
from sentrel.control.commands import (
    PrincipalIssuer,
    ScheduleIssuer,
    UserIssuer,
    issue_command,
)
from sentrel.control.dispatch import BrokerSendError, Senders, SendTarget
from sentrel.control.models import ControlProfile, ZoneSchedule
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device
from sentrel.errors import Conflict, NotFound, ValidationFailed
from sentrel.hierarchy.models import Site
from sentrel.tenancy.models import Tenant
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
NOW = datetime(2026, 11, 21, 9, 0, tzinfo=UTC)
COMMANDS: list[dict[str, Any]] = [
    {
        "name": "set_setpoint",
        "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}],
    },
    {"name": "start_defrost"},
]


@dataclass
class RecordingSender:
    """Records each target; returns ``ref`` or raises ``error``. ``during`` runs inside."""

    ref: str | None = "ref-1"
    error: Exception | None = None
    during: Callable[[], Awaitable[None]] | None = None
    sent: list[SendTarget] = field(default_factory=list)

    async def send(self, target: SendTarget) -> str | None:
        self.sent.append(target)
        if self.during is not None:
            await self.during()
        if self.error is not None:
            raise self.error
        return self.ref


@dataclass
class World:
    tenant: Tenant
    site: Site
    device_type: DeviceType
    device: Device
    gateway_id: uuid.UUID
    broker: RecordingSender
    vendor: RecordingSender
    senders: Senders


def _inner(app: ASGIApp) -> FastAPI:
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    return inner


async def _set_lock(site: Site, locked: bool) -> None:
    async with system_session() as s:
        await s.execute(
            text("update sites set write_locked = :l where id = :id"), {"l": locked, "id": site.id}
        )


async def _world(app: ASGIApp | None = None, *, slug: str = "acme", locked: bool = False) -> World:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    zone = await make_zone(site)
    device_type = await make_device_type(tenant, "Fridge controller")
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {"c": json.dumps(COMMANDS), "id": device_type.id},
        )
    gateway = await make_gateway(site, hardware_id=f"hub-{slug}")
    device = await make_device(zone, device_type, gateway=gateway)
    await _set_lock(site, locked)
    broker, vendor = RecordingSender(), RecordingSender()
    senders = Senders(broker=broker, vendor=vendor)
    if app is not None:
        _inner(app).state.senders = senders
    return World(tenant, site, device_type, device, gateway.id, broker, vendor, senders)


def _url(device_id: object) -> str:
    return f"{API}/devices/{device_id}/commands"


async def _headers(tenant: Tenant, role: str = "operator") -> dict[str, str]:
    user = await make_user(f"{role}@{tenant.slug}.example", tenant=tenant, role=role)
    return auth_headers(user, tenant)


async def _count(conn: AsyncConnection) -> int:
    return int(await conn.scalar(text("select count(*) from commands")) or 0)


SETPOINT = {"name": "set_setpoint", "params": {"value": -18}}


# ---- the checks, in order, before any row ----------------------------------------------


async def test_command_on_locked_site_409_and_no_row(
    app: ASGIApp, client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world(app, locked=True)
    r = await client.post(_url(w.device.id), json=SETPOINT, headers=await _headers(w.tenant))
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "site_write_locked"
    assert await _count(owner_conn) == 0
    assert w.broker.sent == []


async def test_malformed_command_on_locked_site_still_422_and_404(
    app: ASGIApp, client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world(app, locked=True)
    h = await _headers(w.tenant)
    missing = await client.post(_url(uuid.uuid4()), json=SETPOINT, headers=h)
    assert missing.status_code == 404
    bad = await client.post(
        _url(w.device.id), json={"name": "set_setpoint", "params": {"value": 99}}, headers=h
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"]["details"]["errors"][0]["loc"] == ["body", "params.value"]
    assert await _count(owner_conn) == 0


async def test_unknown_command_or_bad_params_422(
    app: ASGIApp, client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world(app)
    h = await _headers(w.tenant)
    for body, loc in (
        ({"name": "reboot"}, "name"),
        ({"name": "set_setpoint"}, "params.value"),
        ({"name": "set_setpoint", "params": {"value": "cold"}}, "params.value"),
        ({"name": "start_defrost", "params": {"x": 1}}, "params.x"),
    ):
        r = await client.post(_url(w.device.id), json=body, headers=h)
        assert r.status_code == 422, (body, r.text)
        assert r.json()["error"]["details"]["errors"][0]["loc"] == ["body", loc], body
    assert await _count(owner_conn) == 0
    assert w.broker.sent == []


async def test_read_only_vendor_409_commands_unsupported_before_any_row(
    app: ASGIApp, client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    w = await _world(app, locked=True)  # checked before the lock
    integration = await make_integration(w.tenant, vendor="polarbase")
    gateway = await make_gateway(
        w.site, "Polar cloud", kind="vendor_cloud", integration=integration
    )
    zone = await make_zone(w.site, "Chiller 2")
    device = await make_device(zone, w.device_type, "polar-1", "Polar 1", gateway=gateway)
    r = await client.post(_url(device.id), json=SETPOINT, headers=await _headers(w.tenant))
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "commands_unsupported"
    assert await _count(owner_conn) == 0
    assert w.vendor.sent == []


async def test_viewer_cannot_command_403(app: ASGIApp, client: httpx.AsyncClient) -> None:
    w = await _world(app)
    r = await client.post(
        _url(w.device.id), json=SETPOINT, headers=await _headers(w.tenant, "viewer")
    )
    assert r.status_code == 403
    _, key = await make_service_key(w.tenant, scopes=("hierarchy:read",))
    r = await client.post(
        _url(w.device.id), json=SETPOINT, headers={"Authorization": f"Bearer {key}"}
    )
    assert r.status_code == 403
    assert w.broker.sent == []


# ---- the flow --------------------------------------------------------------------------


async def test_broker_command_dispatched(app: ASGIApp, client: httpx.AsyncClient) -> None:
    w = await _world(app)
    r = await client.post(_url(w.device.id), json=SETPOINT, headers=await _headers(w.tenant))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "dispatched"
    assert body["retryable"] is None and body["error"] is None
    assert body["vendorRef"] == "ref-1"
    assert body["transport"] == "broker"
    assert body["params"] == {"value": -18.0}
    assert body["siteId"] == str(w.site.id)
    assert body["finishedAt"] is not None
    assert set(body) == {
        "id",
        "deviceId",
        "siteId",
        "name",
        "params",
        "transport",
        "status",
        "retryable",
        "error",
        "vendorRef",
        "issuedByUserId",
        "issuedByPrincipalId",
        "scheduleId",
        "createdAt",
        "finishedAt",
    }
    [target] = w.broker.sent
    assert target == SendTarget(
        command_id=uuid.UUID(body["id"]),
        tenant_id=w.tenant.id,
        gateway_id=w.gateway_id,
        external_id="dev-1",
        name="set_setpoint",
        params={"value": -18.0},
        transport="broker",
        integration=None,
    )
    assert w.vendor.sent == []
    fetched = await client.get(
        f"{API}/commands/{body['id']}", headers=await _headers(w.tenant, "viewer")
    )
    assert fetched.status_code == 200
    assert fetched.json() == body


async def test_missing_broker_sender_is_config() -> None:
    w = await _world()
    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=UserIssuer(uuid.uuid4()),
        senders=Senders(broker=None, vendor=w.vendor),
        now=NOW,
    )
    assert record.status == "rejected"
    assert record.retryable is False
    assert record.error == {"class": "config", "message": commands.MESSAGES["config"]}
    assert w.vendor.sent == []


async def test_lock_taken_between_create_and_send_is_write_locked_and_not_sent(
    owner_conn: AsyncConnection,
) -> None:
    w = await _world()
    seen: dict[str, Any] = {}

    async def lock_it() -> None:
        # The create committed: another connection sees the pending row.
        seen["status"] = await owner_conn.scalar(text("select status from commands"))
        await _set_lock(w.site, True)

    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=UserIssuer(uuid.uuid4()),
        senders=w.senders,
        now=NOW,
        after_create=lock_it,
    )
    assert seen == {"status": "pending"}
    assert w.broker.sent == []
    assert record.status == "rejected"
    assert record.retryable is False
    assert record.error == {"class": "write_locked", "message": commands.MESSAGES["write_locked"]}
    assert record.finished_at is not None
    stored = (await owner_conn.execute(text("select status, error from commands"))).one()
    assert stored.status == "rejected" and stored.error["class"] == "write_locked"


async def test_sender_exception_is_recorded_unexpected() -> None:
    w = await _world()
    w.broker.error = RuntimeError("mqtt://commander:hunter2@broker failed")
    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=UserIssuer(uuid.uuid4()),
        senders=w.senders,
        now=NOW,
    )
    assert record.status == "rejected"
    assert record.retryable is False
    assert record.error == {"class": "unexpected", "message": commands.MESSAGES["unexpected"]}
    assert len(w.broker.sent) == 1


async def test_broker_send_error_is_transient_retryable() -> None:
    w = await _world()
    w.broker.error = BrokerSendError("no PUBACK")
    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=UserIssuer(uuid.uuid4()),
        senders=w.senders,
        now=NOW,
    )
    assert (record.status, record.retryable) == ("rejected", True)
    assert record.error == {"class": "transient", "message": commands.MESSAGES["transient"]}


async def test_record_happens_at_most_once(owner_conn: AsyncConnection) -> None:
    w = await _world()

    async def abandon() -> None:  # what the tick does to a command stuck in pending
        await owner_conn.execute(
            text(
                "update commands set status = 'rejected', retryable = true, "
                'error = \'{"class": "abandoned"}\'::jsonb, finished_at = now()'
            )
        )

    w.broker.during = abandon
    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=UserIssuer(uuid.uuid4()),
        senders=w.senders,
        now=NOW,
    )
    assert record.status == "rejected"
    assert record.error == {"class": "abandoned"}
    assert record.vendor_ref is None


async def test_create_errors_propagate_before_any_row(owner_conn: AsyncConnection) -> None:
    w = await _world(locked=True)
    issuer = ScheduleIssuer(uuid.uuid4())
    with pytest.raises(NotFound):
        await issue_command(
            w.tenant.id,
            uuid.uuid4(),
            "start_defrost",
            {},
            issuer=issuer,
            senders=w.senders,
            now=NOW,
        )
    with pytest.raises(ValidationFailed):
        await issue_command(
            w.tenant.id, w.device.id, "reboot", {}, issuer=issuer, senders=w.senders, now=NOW
        )
    with pytest.raises(Conflict) as locked:
        await issue_command(
            w.tenant.id, w.device.id, "start_defrost", {}, issuer=issuer, senders=w.senders, now=NOW
        )
    assert locked.value.code == "site_write_locked"
    other = await make_tenant("borealis")
    with pytest.raises(NotFound):  # another tenant's device is not found
        await issue_command(
            other.id, w.device.id, "start_defrost", {}, issuer=issuer, senders=w.senders, now=NOW
        )
    assert await _count(owner_conn) == 0


# ---- attribution -----------------------------------------------------------------------


async def test_attribution_user_and_service_key(app: ASGIApp, client: httpx.AsyncClient) -> None:
    w = await _world(app)
    user = await make_user("operator@acme.example", tenant=w.tenant, role="operator")
    by_user = await client.post(
        _url(w.device.id), json=SETPOINT, headers=auth_headers(user, w.tenant)
    )
    assert by_user.status_code == 201, by_user.text
    assert by_user.json()["issuedByUserId"] == str(user.id)
    assert by_user.json()["issuedByPrincipalId"] is None
    assert by_user.json()["scheduleId"] is None
    principal, key = await make_service_key(w.tenant, scopes=("commands:write",))
    by_key = await client.post(
        _url(w.device.id), json=SETPOINT, headers={"Authorization": f"Bearer {key}"}
    )
    assert by_key.status_code == 201, by_key.text
    assert by_key.json()["issuedByPrincipalId"] == str(principal.id)
    assert by_key.json()["issuedByUserId"] is None
    async with system_session() as s:
        profile = ControlProfile(
            tenant_id=w.tenant.id, name="p", device_type_id=w.device_type.id, steps=[]
        )
        s.add(profile)
        await s.flush()
        schedule_row = ZoneSchedule(
            tenant_id=w.tenant.id,
            zone_id=(await make_zone(w.site, "Scheduled")).id,
            profile_id=profile.id,
        )
        s.add(schedule_row)
    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=ScheduleIssuer(schedule := schedule_row.id),
        senders=w.senders,
        now=NOW,
    )
    assert (record.schedule_id, record.issued_by_user_id, record.issued_by_principal_id) == (
        schedule,
        None,
        None,
    )
    assert PrincipalIssuer(principal.id).id == principal.id

    with pytest.raises(IntegrityError, match="ck_commands_issued_by_exactly_one"):
        async with tenant_session(w.tenant.id) as s:
            await s.execute(
                text(
                    "insert into commands (id, tenant_id, device_id, site_id, name, params, "
                    "transport, status, issued_by_user_id, issued_by_principal_id, created_at) "
                    "values (gen_random_uuid(), :t, :d, :s, 'start_defrost', '{}', 'broker', "
                    "'pending', :u, :p, now())"
                ),
                {
                    "t": w.tenant.id,
                    "d": w.device.id,
                    "s": w.site.id,
                    "u": uuid.uuid4(),
                    "p": uuid.uuid4(),
                },
            )
    with pytest.raises(IntegrityError, match="ck_commands_issued_by_exactly_one"):
        async with tenant_session(w.tenant.id) as s:
            await s.execute(
                text(
                    "insert into commands (id, tenant_id, device_id, site_id, name, params, "
                    "transport, status, created_at) values (gen_random_uuid(), :t, :d, :s, "
                    "'start_defrost', '{}', 'broker', 'pending', now())"
                ),
                {"t": w.tenant.id, "d": w.device.id, "s": w.site.id},
            )


# ---- no transaction open during the send -----------------------------------------------

# Every open transaction holds an ExclusiveLock on its own virtual transaction id, and
# pg_locks is visible across roles: this counts the transactions open on app-role backends.
APP_TRANSACTIONS = text(
    "select count(*) from pg_locks l join pg_stat_activity a on a.pid = l.pid "
    "where l.locktype = 'virtualxid' and l.granted and a.usename = 'sentrel_app'"
)


async def test_no_transaction_open_during_send(
    app_engine: AsyncEngine, owner_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    # The probe sees an app-role transaction when there is one (so a 0 below means something).
    async with app_engine.begin() as busy:
        await busy.execute(text("select 1"))
        assert await owner_conn.scalar(APP_TRANSACTIONS) == 1
    assert await owner_conn.scalar(APP_TRANSACTIONS) == 0

    w = await _world()
    seen: dict[str, Any] = {}

    async def probe() -> None:
        async with owner_engine.connect() as conn:
            await conn.execute(text("select set_config('app.scope', 'system', false)"))
            seen["app_transactions"] = await conn.scalar(APP_TRANSACTIONS)
            seen["status"] = await conn.scalar(text("select status from commands"))
            # Nobody holds a lock on the site or the command: NOWAIT fails at once if anyone does.
            await conn.execute(text("select id from sites for update nowait"))
            await conn.execute(text("select id from commands for update nowait"))
            seen["checked"] = True

    w.broker.during = probe
    record = await issue_command(
        w.tenant.id,
        w.device.id,
        "start_defrost",
        {},
        issuer=UserIssuer(uuid.uuid4()),
        senders=w.senders,
        now=NOW,
    )
    assert record.status == "dispatched"
    assert seen == {"app_transactions": 0, "status": "pending", "checked": True}


# ---- reads -----------------------------------------------------------------------------


async def test_commands_list_filters_and_cross_tenant_404(
    app: ASGIApp, client: httpx.AsyncClient
) -> None:
    w = await _world(app)
    device_type = w.device_type
    second = await make_device(
        await make_zone(w.site, "Chiller 2"), device_type, "dev-2", "Device 2"
    )
    other_site = await make_site(w.tenant, "depot-south")
    await _set_lock(other_site, False)
    third = await make_device(
        await make_zone(other_site, "Freezer S"), device_type, "dev-3", "Device 3"
    )
    issuer = UserIssuer(uuid.uuid4())
    ids = []
    for i, device in enumerate((w.device, second, third, w.device)):
        record = await issue_command(
            w.tenant.id,
            device.id,
            "start_defrost",
            {},
            issuer=issuer,
            senders=w.senders,
            now=NOW + timedelta(minutes=i),
        )
        ids.append(str(record.id))
    w.broker.error = RuntimeError("down")
    rejected = await issue_command(
        w.tenant.id,
        third.id,
        "start_defrost",
        {},
        issuer=issuer,
        senders=w.senders,
        now=NOW + timedelta(minutes=9),
    )
    h = await _headers(w.tenant, "viewer")

    async def listed(query: str = "") -> list[str]:
        r = await client.get(f"{API}/commands{query}", headers=h)
        assert r.status_code == 200, r.text
        return [c["id"] for c in r.json()["items"]]

    assert await listed() == [str(rejected.id), *reversed(ids)]  # newest first
    assert await listed(f"?deviceId={w.device.id}") == [ids[3], ids[0]]
    assert await listed(f"?siteId={other_site.id}") == [str(rejected.id), ids[2]]
    assert await listed("?status=rejected") == [str(rejected.id)]
    assert await listed("?status=dispatched&limit=2") == [ids[3], ids[2]]
    bad = await client.get(f"{API}/commands?status=done", headers=h)
    assert bad.status_code == 422

    other = await make_tenant("borealis")
    other_headers = await _headers(other, "admin")
    assert (await client.get(f"{API}/commands/{ids[0]}", headers=other_headers)).status_code == 404
    listing = await client.get(f"{API}/commands", headers=other_headers)
    assert listing.json()["items"] == []
    posted = await client.post(_url(w.device.id), json=SETPOINT, headers=other_headers)
    assert posted.status_code == 404
    assert (await client.get(f"{API}/commands/{uuid.uuid4()}", headers=h)).status_code == 404
