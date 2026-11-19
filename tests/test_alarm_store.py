"""The alarms table and its store: one open alarm per (target, rule), and the transitions."""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.alarms import store
from sentrel.db.session import tenant_session
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Site, Zone
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"
TIMEOUT = 10  # seconds; a safety net only, never the synchronisation mechanism
RULE = "threshold:too_warm"


@dataclass
class Target:
    tenant: Tenant
    site: Site
    zone: Zone
    gateway: Gateway
    device: Device


async def _target(slug: str = "acme") -> Target:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    zone = await make_zone(site)
    gateway = await make_gateway(site, hardware_id=f"gw-{slug}")
    device = await make_device(zone, await make_device_type(tenant), gateway=gateway)
    return Target(tenant, site, zone, gateway, device)


async def _raise(
    t: Target,
    *,
    value: Any = 9.5,
    severity: str = "major",
    now: datetime | None = None,
    rule_key: str = RULE,
    gateway: bool = False,
) -> str:
    async with tenant_session(t.tenant.id) as db:
        target = t.gateway.id if gateway else t.device.id
        await store.lock_target(db, target)
        return await store.raise_or_touch(
            db,
            tenant_id=t.tenant.id,
            device_id=None if gateway else t.device.id,
            gateway_id=t.gateway.id if gateway else None,
            rule_key="gateway_silence" if gateway else rule_key,
            kind="gateway_silence" if gateway else "threshold",
            severity=severity,
            condition=None if gateway else "air.temperature > 8",
            value=value,
            now=now or datetime.now(UTC),
        )


async def _alarms(conn: AsyncConnection, target_id: uuid.UUID) -> list[Any]:
    result = await conn.execute(
        text(
            "select * from alarms where device_id = :t or gateway_id = :t "
            "order by created_at, raised_at"
        ),
        {"t": target_id},
    )
    return list(result.mappings())


async def _admin(tenant: Tenant) -> dict[str, str]:
    user = await make_user(f"admin@{tenant.slug}.example", tenant=tenant, role="admin")
    return auth_headers(user, tenant)


async def test_raise_then_touch_keeps_one_row(owner_conn: AsyncConnection) -> None:
    t = await _target()
    first = datetime.now(UTC) - timedelta(minutes=5)
    assert await _raise(t, value=9.5, severity="minor", now=first) == "raised"
    later = datetime.now(UTC)
    assert await _raise(t, value=11.0, severity="critical", now=later) == "touched"
    rows = await _alarms(owner_conn, t.device.id)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "active"
    assert row["raised_at"] == first
    assert row["last_evaluated_at"] == later
    assert row["last_value"] == 11.0
    assert row["severity"] == "critical"
    assert row["kind"] == "threshold" and row["rule_key"] == RULE
    assert row["condition"] == "air.temperature > 8"


@pytest.mark.parametrize("status", ["acknowledged", "shelved"])
async def test_touch_keeps_shelved_and_acknowledged_status(
    owner_conn: AsyncConnection, status: str
) -> None:
    t = await _target()
    await _raise(t)
    user = uuid.uuid4()
    until = datetime.now(UTC) + timedelta(hours=1)
    await owner_conn.execute(
        text(
            "update alarms set status = :s, acknowledged_at = now(), acknowledged_by = :u, "
            "shelved_at = case when :s = 'shelved' then now() end, "
            "shelved_until = case when :s = 'shelved' then cast(:until as timestamptz) end, "
            "shelved_by = case when :s = 'shelved' then cast(:u as uuid) end "
            "where device_id = :d"
        ),
        {"s": status, "u": user, "until": until, "d": t.device.id},
    )
    before = (await _alarms(owner_conn, t.device.id))[0]
    assert await _raise(t, value=12.0) == "touched"
    after = (await _alarms(owner_conn, t.device.id))[0]
    assert after["status"] == status
    assert after["last_value"] == 12.0
    for column in (
        "raised_at",
        "acknowledged_at",
        "acknowledged_by",
        "shelved_at",
        "shelved_until",
        "shelved_by",
        "cleared_at",
        "clear_reason",
    ):
        assert after[column] == before[column], column


async def test_clear_then_raise_creates_new_alarm(owner_conn: AsyncConnection) -> None:
    t = await _target()
    await _raise(t)
    async with tenant_session(t.tenant.id) as db:
        await store.lock_target(db, t.device.id)
        cleared = await store.clear_open(
            db, device_id=t.device.id, rule_keys=None, reason="recovered", now=datetime.now(UTC)
        )
    assert cleared == 1
    assert await _raise(t) == "raised"
    rows = await _alarms(owner_conn, t.device.id)
    assert [(r["status"], r["clear_reason"]) for r in rows] == [
        ("cleared", "recovered"),
        ("active", None),
    ]
    assert rows[0]["cleared_at"] is not None and rows[0]["cleared_by"] is None


async def test_clear_open_limits_to_rule_keys_and_records_person(
    owner_conn: AsyncConnection,
) -> None:
    t = await _target()
    await _raise(t, rule_key="threshold:a")
    await _raise(t, rule_key="threshold:b")
    person = uuid.uuid4()
    async with tenant_session(t.tenant.id) as db:
        cleared = await store.clear_open(
            db,
            device_id=t.device.id,
            rule_keys=["threshold:a"],
            reason="manual",
            now=datetime.now(UTC),
            by=person,
            notes="checked the door",
        )
        assert cleared == 1
        # Already cleared: nothing open left for that rule.
        again = await store.clear_open(
            db,
            device_id=t.device.id,
            rule_keys=["threshold:a"],
            reason="manual",
            now=datetime.now(UTC),
        )
        assert again == 0
    rows = {r["rule_key"]: r for r in await _alarms(owner_conn, t.device.id)}
    assert rows["threshold:a"]["status"] == "cleared"
    assert rows["threshold:a"]["cleared_by"] == person
    assert rows["threshold:a"]["notes"] == "checked the door"
    assert rows["threshold:b"]["status"] == "active"


async def test_gateway_alarm_raise_touch_and_clear(owner_conn: AsyncConnection) -> None:
    t = await _target()
    assert await _raise(t, gateway=True, value=None) == "raised"
    assert await _raise(t, gateway=True, value=None) == "touched"
    async with tenant_session(t.tenant.id) as db:
        cleared = await store.clear_open(
            db,
            gateway_id=t.gateway.id,
            rule_keys=None,
            reason="recovered",
            now=datetime.now(UTC),
        )
    assert cleared == 1
    rows = await _alarms(owner_conn, t.gateway.id)
    assert [(r["status"], r["device_id"], r["kind"]) for r in rows] == [
        ("cleared", None, "gateway_silence")
    ]


async def _insert(conn: AsyncConnection, t: Target, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": t.tenant.id,
        "device_id": t.device.id,
        "gateway_id": None,
        "rule_key": RULE,
        "kind": "threshold",
        "status": "active",
        "clear_reason": None,
        "cleared_at": None,
    }
    values.update(overrides)
    await conn.execute(
        text(
            "insert into alarms (id, tenant_id, device_id, gateway_id, rule_key, kind, "
            "severity, status, raised_at, last_evaluated_at, clear_reason, cleared_at) "
            "values (:id, :tenant_id, :device_id, :gateway_id, :rule_key, :kind, 'warning', "
            ":status, now(), now(), :clear_reason, :cleared_at)"
        ),
        values,
    )


async def test_unique_open_per_target_rule(owner_conn: AsyncConnection) -> None:
    t = await _target()
    await _insert(owner_conn, t)
    with pytest.raises(IntegrityError, match="uq_alarms_device_id_rule_key_open"):
        await _insert(owner_conn, t)
    # A cleared one does not count, nor does another rule.
    await _insert(
        owner_conn, t, status="cleared", clear_reason="manual", cleared_at=datetime.now(UTC)
    )
    await _insert(owner_conn, t, rule_key="threshold:other")
    gw = {"device_id": None, "gateway_id": t.gateway.id, "rule_key": "gateway_silence"}
    await _insert(owner_conn, t, kind="gateway_silence", **gw)
    with pytest.raises(IntegrityError, match="uq_alarms_gateway_id_rule_key_open"):
        await _insert(owner_conn, t, kind="gateway_silence", **gw)


async def test_device_and_gateway_targets_are_exclusive(owner_conn: AsyncConnection) -> None:
    t = await _target()
    with pytest.raises(IntegrityError, match="ck_alarms_one_target"):
        await _insert(owner_conn, t, gateway_id=t.gateway.id)
    with pytest.raises(IntegrityError, match="ck_alarms_one_target"):
        await _insert(owner_conn, t, device_id=None)


async def test_target_must_belong_to_the_alarms_tenant(owner_conn: AsyncConnection) -> None:
    t = await _target()
    other = await make_tenant("borealis")
    with pytest.raises(IntegrityError, match="fk_alarms_tenant_id_device_id_devices"):
        await _insert(owner_conn, t, tenant_id=other.id)


async def test_clear_reason_set_exactly_when_cleared(owner_conn: AsyncConnection) -> None:
    t = await _target()
    now = datetime.now(UTC)
    with pytest.raises(IntegrityError, match="ck_alarms_cleared_fields"):
        await _insert(owner_conn, t, status="cleared", cleared_at=now)
    with pytest.raises(IntegrityError, match="ck_alarms_cleared_fields"):
        await _insert(owner_conn, t, status="cleared", clear_reason="manual")
    with pytest.raises(IntegrityError, match="ck_alarms_cleared_fields"):
        await _insert(owner_conn, t, clear_reason="manual", cleared_at=now)
    with pytest.raises(IntegrityError, match="ck_alarms_clear_reason"):
        await _insert(owner_conn, t, status="cleared", clear_reason="bored", cleared_at=now)
    with pytest.raises(IntegrityError, match="ck_alarms_status"):
        await _insert(owner_conn, t, status="snoozed")
    await _insert(owner_conn, t, status="cleared", clear_reason="target_deleted", cleared_at=now)


async def test_concurrent_raise_yields_one_alarm(owner_conn: AsyncConnection) -> None:
    t = await _target()
    results = await asyncio.wait_for(asyncio.gather(_raise(t), _raise(t)), timeout=TIMEOUT)
    assert sorted(results) == ["raised", "touched"]
    assert len(await _alarms(owner_conn, t.device.id)) == 1


async def _wait_until_blocked_by(conn: AsyncConnection, pid: int, task: asyncio.Task[Any]) -> None:
    async with asyncio.timeout(TIMEOUT):
        while True:
            blocked = await conn.execute(
                text(
                    "select exists(select 1 from pg_stat_activity "
                    "where :pid = any(pg_blocking_pids(pid)))"
                ),
                {"pid": pid},
            )
            if blocked.scalar_one():
                return
            assert not task.done(), "the second transaction did not wait for the target lock"
            await asyncio.sleep(0.01)


async def test_clear_racing_raise(owner_conn: AsyncConnection) -> None:
    t = await _target()
    await _raise(t)
    raising: asyncio.Task[str] | None = None
    try:
        async with tenant_session(t.tenant.id) as a:
            a_pid = (await a.execute(text("select pg_backend_pid()"))).scalar_one()
            await store.lock_target(a, t.device.id)
            assert (
                await store.clear_open(
                    a,
                    device_id=t.device.id,
                    rule_keys=None,
                    reason="recovered",
                    now=datetime.now(UTC),
                )
                == 1
            )
            raising = asyncio.create_task(_raise(t, value=13.0))
            await _wait_until_blocked_by(owner_conn, a_pid, raising)
        assert await asyncio.wait_for(raising, timeout=TIMEOUT) == "raised"
    finally:
        if raising is not None and not raising.done():
            raising.cancel()
            await asyncio.gather(raising, return_exceptions=True)
    rows = await _alarms(owner_conn, t.device.id)
    assert [(r["status"], r["last_value"]) for r in rows] == [
        ("cleared", 9.5),
        ("active", 13.0),
    ]


async def test_different_targets_do_not_share_a_lock() -> None:
    t = await _target()
    async with tenant_session(t.tenant.id) as a:
        await store.lock_target(a, t.device.id)
        async with tenant_session(t.tenant.id) as b:
            await asyncio.wait_for(store.lock_target(b, t.gateway.id), timeout=TIMEOUT)


async def test_device_delete_clears_its_alarms(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    tenant = await make_tenant("acme")
    zone = await make_zone(await make_site(tenant))
    # No gateway given: the device gets its own self_reporting one, deleted with it.
    device = await make_device(zone, await make_device_type(tenant))
    async with tenant_session(tenant.id) as db:
        await store.raise_or_touch(
            db,
            tenant_id=tenant.id,
            device_id=device.id,
            rule_key=RULE,
            kind="threshold",
            severity="major",
            condition="air.temperature > 8",
            value=9.0,
            now=datetime.now(UTC),
        )
        await store.raise_or_touch(
            db,
            tenant_id=tenant.id,
            gateway_id=device.gateway_id,
            rule_key="gateway_silence",
            kind="gateway_silence",
            severity="major",
            condition=None,
            value=None,
            now=datetime.now(UTC),
        )
    r = await client.delete(f"{API}/devices/{device.id}", headers=await _admin(tenant))
    assert r.status_code == 204, r.text
    for target in (device.id, device.gateway_id):
        rows = await _alarms(owner_conn, target)
        assert [(x["status"], x["clear_reason"]) for x in rows] == [("cleared", "target_deleted")]


async def test_zone_delete_clears_device_alarms(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    t = await _target()
    await _raise(t)
    r = await client.delete(f"{API}/zones/{t.zone.id}", headers=await _admin(t.tenant))
    assert r.status_code == 204, r.text
    rows = await _alarms(owner_conn, t.device.id)
    assert [(x["status"], x["clear_reason"]) for x in rows] == [("cleared", "target_deleted")]


async def test_site_delete_clears_device_alarms(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    t = await _target()
    await _raise(t)
    await _raise(t, gateway=True, value=None)
    bystander = await _target("borealis")
    await _raise(bystander)
    r = await client.delete(f"{API}/sites/{t.site.id}", headers=await _admin(t.tenant))
    assert r.status_code == 204, r.text
    for target in (t.device.id, t.gateway.id):
        rows = await _alarms(owner_conn, target)
        assert [(x["status"], x["clear_reason"]) for x in rows] == [("cleared", "target_deleted")]
    assert [x["status"] for x in await _alarms(owner_conn, bystander.device.id)] == ["active"]


async def test_gateway_delete_clears_its_alarms(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    t = await _target()
    spare = await make_gateway(t.site, "Spare", hardware_id="gw-spare")
    async with tenant_session(t.tenant.id) as db:
        await store.raise_or_touch(
            db,
            tenant_id=t.tenant.id,
            gateway_id=spare.id,
            rule_key="gateway_silence",
            kind="gateway_silence",
            severity="major",
            condition=None,
            value=None,
            now=datetime.now(UTC),
        )
    r = await client.delete(f"{API}/gateways/{spare.id}", headers=await _admin(t.tenant))
    assert r.status_code == 204, r.text
    rows = await _alarms(owner_conn, spare.id)
    assert [(x["status"], x["clear_reason"]) for x in rows] == [("cleared", "target_deleted")]


async def test_clear_for_targets_counts_every_open_alarm(owner_conn: AsyncConnection) -> None:
    t = await _target()
    await _raise(t, rule_key="threshold:a")
    await _raise(t, rule_key="threshold:b")
    await _raise(t, gateway=True, value=None)
    async with tenant_session(t.tenant.id) as db:
        cleared = await store.clear_for_targets(
            db,
            device_ids=[t.device.id],
            gateway_ids=[t.gateway.id],
            reason="not_in_service",
            now=datetime.now(UTC),
        )
        assert cleared == 3
        assert (
            await store.clear_for_targets(db, reason="not_in_service", now=datetime.now(UTC)) == 0
        )
    rows = await _alarms(owner_conn, t.device.id) + await _alarms(owner_conn, t.gateway.id)
    assert {(x["status"], x["clear_reason"]) for x in rows} == {("cleared", "not_in_service")}


async def test_other_tenant_cannot_see_alarms() -> None:
    a = await _target("acme")
    b = await _target("borealis")
    await _raise(a)
    async with tenant_session(b.tenant.id) as db:
        assert (await db.execute(text("select count(*) from alarms"))).scalar_one() == 0
        # Nor clear them: the update sees no rows.
        assert (
            await store.clear_open(
                db, device_id=a.device.id, rule_keys=None, reason="manual", now=datetime.now(UTC)
            )
            == 0
        )
    async with tenant_session(a.tenant.id) as db:
        assert (await db.execute(text("select count(*) from alarms"))).scalar_one() == 1
