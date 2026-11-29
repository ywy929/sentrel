"""The alarm workflow API: list, summary, get, acknowledge, shelve, unshelve, clear."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from sentrel.alarms.routes import acknowledge
from sentrel.alarms.store import raise_or_touch
from sentrel.db.session import tenant_session
from sentrel.devices.models import Device, Gateway
from sentrel.identity.principal import ROLE_SCOPES, SERVICE_SCOPES, Principal
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)
from tests.test_alarm_thresholds import TOO_WARM, _ingest, _world

API = "/api/v1"
URL = f"{API}/alarms"
TIMEOUT = 10  # seconds; a safety net only


async def _raise(
    tenant: Tenant,
    *,
    device: Device | None = None,
    gateway: Gateway | None = None,
    key: str = "too_warm",
    severity: str = "major",
    now: datetime | None = None,
) -> uuid.UUID:
    kind = "threshold" if device is not None else "gateway_silence"
    rule_key = f"threshold:{key}" if device is not None else "gateway_silence"
    target = device.id if device is not None else gateway.id  # type: ignore[union-attr]
    column = "device_id" if device is not None else "gateway_id"
    async with tenant_session(tenant.id) as s:
        await raise_or_touch(
            s,
            tenant_id=tenant.id,
            device_id=device.id if device is not None else None,
            gateway_id=gateway.id if gateway is not None else None,
            rule_key=rule_key,
            kind=kind,
            severity=severity,
            condition="air.temperature > 8" if device is not None else None,
            value=9.5 if device is not None else None,
            now=now or datetime.now(UTC),
        )
        row = await s.execute(
            text(
                f"select id from alarms where {column} = :t and rule_key = :k "  # noqa: S608
                "and status <> 'cleared'"
            ),
            {"t": target, "k": rule_key},
        )
        return uuid.UUID(str(row.scalar_one()))


class Env:
    tenant: Tenant
    device: Device
    gateway: Gateway
    zone_id: uuid.UUID
    site_id: uuid.UUID
    admin: dict[str, str]
    operator: dict[str, str]
    viewer: dict[str, str]
    admin_id: uuid.UUID
    operator_id: uuid.UUID


async def _env(slug: str = "acme") -> Env:
    e = Env()
    e.tenant = await make_tenant(slug)
    site = await make_site(e.tenant)
    zone = await make_zone(site)
    e.zone_id, e.site_id = zone.id, site.id
    dtype = await make_device_type(e.tenant)
    e.gateway = await make_gateway(site, "Hub", hardware_id=f"hw-{slug}")
    e.device = await make_device(zone, dtype, "dev-1", "Probe One", gateway=e.gateway)
    admin = await make_user(f"admin@{slug}.example", tenant=e.tenant, role="admin")
    op = await make_user(f"op@{slug}.example", tenant=e.tenant, role="operator")
    viewer = await make_user(f"viewer@{slug}.example", tenant=e.tenant, role="viewer")
    e.admin, e.operator, e.viewer = (auth_headers(u, e.tenant) for u in (admin, op, viewer))
    e.admin_id, e.operator_id = admin.id, op.id
    return e


async def _get(client: httpx.AsyncClient, e: Env, alarm_id: uuid.UUID) -> dict[str, Any]:
    r = await client.get(f"{URL}/{alarm_id}", headers=e.viewer)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def _post(
    client: httpx.AsyncClient,
    e: Env,
    alarm_id: uuid.UUID,
    action: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.post(f"{URL}/{alarm_id}/{action}", json=body, headers=headers or e.operator)


def _until(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def test_scopes() -> None:
    assert "alarms:read" in SERVICE_SCOPES
    assert "alarms:write" not in SERVICE_SCOPES
    for role in ("viewer", "operator", "admin"):
        assert "alarms:read" in ROLE_SCOPES[role]
    assert "alarms:write" not in ROLE_SCOPES["viewer"]
    assert "alarms:write" in ROLE_SCOPES["operator"]
    assert "alarms:write" in ROLE_SCOPES["admin"]


async def test_list_defaults_to_active_and_acknowledged(client: httpx.AsyncClient) -> None:
    e = await _env()
    active = await _raise(e.tenant, device=e.device, key="a")
    acked = await _raise(e.tenant, device=e.device, key="b")
    shelved = await _raise(e.tenant, device=e.device, key="c")
    cleared = await _raise(e.tenant, device=e.device, key="d")
    assert (await _post(client, e, acked, "acknowledge")).status_code == 200
    assert (await _post(client, e, shelved, "shelve", {"until": _until(2)})).status_code == 200
    assert (await _post(client, e, cleared, "clear")).status_code == 200

    r = await client.get(URL, headers=e.viewer)
    assert r.status_code == 200
    assert {i["id"] for i in r.json()["items"]} == {str(active), str(acked)}
    r = await client.get(URL, params={"status": ["shelved", "cleared"]}, headers=e.viewer)
    assert {i["id"] for i in r.json()["items"]} == {str(shelved), str(cleared)}


async def test_list_filters(client: httpx.AsyncClient) -> None:
    e = await _env()
    site2 = await make_site(e.tenant, "depot-south")
    zone2 = await make_zone(site2, "Freezer 2")
    dtype = await make_device_type(e.tenant, "Other")
    gw2 = await make_gateway(site2, "Hub 2", hardware_id="hw-2")
    dev2 = await make_device(zone2, dtype, "dev-2", "Probe Two", gateway=gw2)
    base = datetime.now(UTC) - timedelta(hours=10)
    h = timedelta(hours=1)
    a1 = await _raise(e.tenant, device=e.device, key="a", severity="critical", now=base)
    a2 = await _raise(e.tenant, device=e.device, key="b", severity="minor", now=base + h)
    a3 = await _raise(e.tenant, device=dev2, key="a", severity="major", now=base + 2 * h)
    g1 = await _raise(e.tenant, gateway=e.gateway, severity="warning", now=base + 3 * h)

    async def ids(**params: Any) -> list[str]:
        r = await client.get(URL, params=params, headers=e.viewer)
        assert r.status_code == 200, r.text
        return [i["id"] for i in r.json()["items"]]

    assert await ids() == [str(g1), str(a3), str(a2), str(a1)]  # newest first
    assert await ids(severity=["critical", "minor"]) == [str(a2), str(a1)]
    assert await ids(kind="gateway_silence") == [str(g1)]
    assert await ids(kind="threshold") == [str(a3), str(a2), str(a1)]
    # A rule, by its stored key: the report's temperature alarms without the doors'.
    assert await ids(ruleKey=["threshold:a"]) == [str(a3), str(a1)]
    assert await ids(ruleKey=["threshold:a", "threshold:b"]) == [str(a3), str(a2), str(a1)]
    assert await ids(deviceId=str(dev2.id)) == [str(a3)]
    assert await ids(gatewayId=str(e.gateway.id)) == [str(g1)]
    assert await ids(zoneId=str(e.zone_id)) == [str(a2), str(a1)]  # excludes gateway alarms
    assert await ids(siteId=str(e.site_id)) == [str(g1), str(a2), str(a1)]  # both kinds
    assert await ids(siteId=str(site2.id)) == [str(a3)]
    frm = (base + h).isoformat()
    to = (base + 3 * h).isoformat()
    assert await ids(**{"from": frm, "to": to}) == [str(a3), str(a2)]  # to is exclusive

    # Cursor pages over 4 rows, including an exact-multiple last page.
    for limit, sizes in ((2, [2, 2]), (3, [3, 1]), (4, [4]), (1, [1, 1, 1, 1])):
        seen: list[str] = []
        got: list[int] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor
            body = (await client.get(URL, params=params, headers=e.viewer)).json()
            got.append(len(body["items"]))
            seen += [i["id"] for i in body["items"]]
            cursor = body["nextCursor"]
            if cursor is None:
                break
        assert got == sizes
        assert seen == [str(g1), str(a3), str(a2), str(a1)]

    for bad in ("!!", "e30=", "W10="):
        r = await client.get(URL, params={"cursor": bad}, headers=e.viewer)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_cursor"
    for limit in (0, 201):
        assert (await client.get(URL, params={"limit": limit}, headers=e.viewer)).status_code == 422


async def test_item_shape_and_targets(client: httpx.AsyncClient) -> None:
    e = await _env()
    d = await _raise(e.tenant, device=e.device)
    g = await _raise(e.tenant, gateway=e.gateway)
    dev = await _get(client, e, d)
    assert dev["target"] == {"type": "device", "id": str(e.device.id), "name": "Probe One"}
    assert dev["zoneId"] == str(e.zone_id)
    assert dev["siteId"] == str(e.site_id)
    assert dev["ruleKey"] == "threshold:too_warm"
    assert dev["lastValue"] == 9.5
    gw = await _get(client, e, g)
    assert gw["target"] == {"type": "gateway", "id": str(e.gateway.id), "name": "Hub"}
    assert gw["zoneId"] is None
    assert gw["siteId"] == str(e.site_id)


async def test_cleared_alarm_of_deleted_target_still_readable(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    assert (await _post(client, e, a, "clear")).status_code == 200
    await owner_conn.execute(
        text("update devices set deleted_at = now() where id = :d"), {"d": e.device.id}
    )
    body = await _get(client, e, a)
    assert body["status"] == "cleared"
    assert body["target"]["name"] == "Probe One"
    assert body["zoneId"] == str(e.zone_id)


async def test_summary_counts_shelved_separately(client: httpx.AsyncClient) -> None:
    e = await _env()
    site2 = await make_site(e.tenant, "depot-south")
    gw2 = await make_gateway(site2, "Hub 2", hardware_id="hw-2")
    await _raise(e.tenant, device=e.device, key="a", severity="critical")
    b = await _raise(e.tenant, device=e.device, key="b", severity="critical")
    c = await _raise(e.tenant, device=e.device, key="c", severity="minor")
    d = await _raise(e.tenant, device=e.device, key="d", severity="major")
    await _raise(e.tenant, device=e.device, key="e", severity="major")
    await _raise(e.tenant, gateway=gw2, severity="warning")
    await _post(client, e, b, "acknowledge")
    await _post(client, e, c, "shelve", {"until": _until(1)})
    await _post(client, e, d, "clear")

    r = await client.get(f"{URL}/summary", headers=e.viewer)
    assert r.status_code == 200
    assert r.json() == {
        "open": {"active": 3, "acknowledged": 1},
        "shelved": 1,
        "bySeverity": {"critical": 2, "major": 1, "minor": 0, "warning": 1},
    }
    r = await client.get(f"{URL}/summary", params={"siteId": str(e.site_id)}, headers=e.viewer)
    assert r.json()["open"] == {"active": 2, "acknowledged": 1}
    assert r.json()["shelved"] == 1
    r = await client.get(f"{URL}/summary", params={"zoneId": str(e.zone_id)}, headers=e.viewer)
    assert r.json()["open"] == {"active": 2, "acknowledged": 1}


async def test_acknowledge_records_user_and_is_idempotent(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    r = await _post(client, e, a, "acknowledge")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "acknowledged"
    assert body["acknowledgedBy"] == str(e.operator_id)
    first_at = body["acknowledgedAt"]
    assert first_at is not None
    r = await _post(client, e, a, "acknowledge", headers=e.admin)
    assert r.status_code == 200
    assert r.json()["acknowledgedBy"] == str(e.operator_id)
    assert r.json()["acknowledgedAt"] == first_at


async def test_acknowledge_cleared_409(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    await _post(client, e, a, "clear")
    r = await _post(client, e, a, "acknowledge")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "alarm_cleared"


async def test_acknowledge_shelved_409(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    await _post(client, e, a, "shelve", {"until": _until(1)})
    r = await _post(client, e, a, "acknowledge")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "alarm_shelved"


async def test_shelve_and_unshelve_restore_prior_status(client: httpx.AsyncClient) -> None:
    e = await _env()
    plain = await _raise(e.tenant, device=e.device, key="a")
    acked = await _raise(e.tenant, device=e.device, key="b")
    await _post(client, e, acked, "acknowledge")

    r = await _post(client, e, plain, "shelve", {"until": _until(2)})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "shelved"
    assert body["shelvedBy"] == str(e.operator_id)
    first_until = body["shelvedUntil"]
    r = await _post(client, e, plain, "shelve", {"until": _until(5)})  # already shelved: updates
    assert r.status_code == 200
    assert r.json()["status"] == "shelved"
    assert r.json()["shelvedUntil"] != first_until
    r = await _post(client, e, plain, "unshelve")
    assert r.status_code == 200
    assert r.json()["status"] == "active"
    assert r.json()["shelvedUntil"] is None

    await _post(client, e, acked, "shelve", {"until": _until(2)})
    r = await _post(client, e, acked, "unshelve")
    assert r.json()["status"] == "acknowledged"
    assert r.json()["acknowledgedBy"] == str(e.operator_id)

    for target in (plain, acked):  # open but not shelved
        r = await _post(client, e, target, "unshelve")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "alarm_not_shelved"
    await _post(client, e, plain, "clear")
    r = await _post(client, e, plain, "unshelve")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "alarm_not_shelved"


async def test_shelve_until_bounds_422(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    for until in (_until(-1), _until(7 * 24 + 1)):
        r = await _post(client, e, a, "shelve", {"until": until})
        assert r.status_code == 422
    r = await _post(client, e, a, "shelve", {"until": "2030-01-01T00:00:00"})
    assert r.status_code == 422
    assert (await _post(client, e, a, "shelve", {})).status_code == 422
    assert (await _post(client, e, a, "shelve", {"until": _until(7 * 24 - 1)})).status_code == 200


async def test_shelve_cleared_409(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    await _post(client, e, a, "clear")
    r = await _post(client, e, a, "shelve", {"until": _until(1)})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "alarm_cleared"


async def test_clear_is_idempotent_and_records_user(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    await _post(client, e, a, "shelve", {"until": _until(1)})
    r = await _post(client, e, a, "clear")
    assert r.status_code == 200
    body = r.json()
    assert (body["status"], body["clearReason"], body["clearedBy"]) == (
        "cleared",
        "manual",
        str(e.operator_id),
    )
    again = await _post(client, e, a, "clear", headers=e.admin)
    assert again.status_code == 200
    assert again.json()["clearedBy"] == str(e.operator_id)
    assert again.json()["clearedAt"] == body["clearedAt"]


async def test_clear_manual_then_reraise_on_next_reading(client: httpx.AsyncClient) -> None:
    w = await _world([TOO_WARM])
    admin = await make_user("admin@acme.example", tenant=w.tenant, role="admin")
    headers = auth_headers(admin, w.tenant)
    await _ingest(client, w, {"air.temperature": 9.5}, minutes_ago=3)
    first = (await client.get(URL, headers=headers)).json()["items"]
    assert len(first) == 1
    r = await client.post(f"{URL}/{first[0]['id']}/clear", headers=headers)
    assert r.status_code == 200
    assert (await client.get(URL, headers=headers)).json()["items"] == []
    await _ingest(client, w, {"air.temperature": 9.7}, minutes_ago=1)
    second = (await client.get(URL, headers=headers)).json()["items"]
    assert len(second) == 1
    assert second[0]["id"] != first[0]["id"]
    assert second[0]["status"] == "active"


async def test_viewer_cannot_transition_403(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    for action, body in (
        ("acknowledge", None),
        ("shelve", {"until": _until(1)}),
        ("unshelve", None),
        ("clear", None),
    ):
        r = await _post(client, e, a, action, body, headers=e.viewer)
        assert r.status_code == 403, action
    assert (await _get(client, e, a))["status"] == "active"


async def test_service_key_cannot_transition_403(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    r = await client.post(
        f"{API}/service-principals",
        json={"name": "bad", "scopes": ["alarms:write"]},
        headers=e.admin,
    )
    assert r.status_code == 422
    r = await client.post(
        f"{API}/service-principals",
        json={"name": "reader", "scopes": ["alarms:read"]},
        headers=e.admin,
    )
    assert r.status_code == 201, r.text
    key = {"Authorization": f"Bearer {r.json()['key']}"}
    assert (await client.get(URL, headers=key)).status_code == 200
    assert (await client.post(f"{URL}/{a}/acknowledge", headers=key)).status_code == 403


async def test_other_tenant_alarm_404(client: httpx.AsyncClient) -> None:
    a = await _env("acme")
    b = await _env("borealis")
    alarm = await _raise(b.tenant, device=b.device)
    assert (await client.get(f"{URL}/{alarm}", headers=a.admin)).status_code == 404
    for action, body in (
        ("acknowledge", None),
        ("shelve", {"until": _until(1)}),
        ("unshelve", None),
        ("clear", None),
    ):
        r = await _post(client, a, alarm, action, body, headers=a.admin)
        assert r.status_code == 404, action
    assert (await client.get(f"{URL}/{uuid.uuid4()}", headers=a.admin)).status_code == 404
    assert (await _get(client, b, alarm))["status"] == "active"
    assert (await client.get(URL, headers=a.admin)).json()["items"] == []


async def test_notes_append(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    assert (await _get(client, e, a))["notes"] is None
    r = await _post(client, e, a, "acknowledge", {"notes": "looking into it"})
    assert r.status_code == 200
    r = await _post(client, e, a, "shelve", {"until": _until(1), "notes": "door repair"}, e.admin)
    lines = r.json()["notes"].split("\n")
    assert len(lines) == 2
    assert lines[0].startswith("[20")
    assert lines[0].endswith(f"Z {e.operator_id}] looking into it")
    assert lines[1].endswith(f"Z {e.admin_id}] door repair")
    await _post(client, e, a, "unshelve")  # no body: notes unchanged
    assert (await _get(client, e, a))["notes"].count("\n") == 1
    assert (await _post(client, e, a, "clear", {"notes": "x" * 1000})).status_code == 200


async def test_notes_over_limit_422_leaves_alarm_untouched(client: httpx.AsyncClient) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    r = await _post(client, e, a, "acknowledge", {"notes": "x" * 1001})
    assert r.status_code == 422
    assert (await _get(client, e, a))["status"] == "active"


async def _pid(db: AsyncSession) -> int:
    return int((await db.execute(text("select pg_backend_pid()"))).scalar_one())


async def test_concurrent_acknowledge_keeps_first_actor(owner_conn: AsyncConnection) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)

    def principal(user_id: uuid.UUID) -> Principal:
        return Principal(
            kind="user",
            id=user_id,
            tenant_id=e.tenant.id,
            scopes=ROLE_SCOPES["operator"],
            platform_admin=False,
        )

    async def second(pid_ready: asyncio.Future[int]) -> Any:
        async with tenant_session(e.tenant.id) as db:
            pid_ready.set_result(await _pid(db))
            return await acknowledge(a, principal(e.admin_id), db)

    async with tenant_session(e.tenant.id) as t1:
        first = await acknowledge(a, principal(e.operator_id), t1)
        assert first.acknowledged_by == e.operator_id
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(second(ready))
        async with asyncio.timeout(TIMEOUT):
            pid = await ready
            while True:
                waiting = await owner_conn.execute(
                    text("select exists(select 1 from pg_locks where pid = :p and not granted)"),
                    {"p": pid},
                )
                if waiting.scalar_one():
                    break
                assert not task.done(), "T2 finished without waiting for T1"
                await asyncio.sleep(0)
    async with asyncio.timeout(TIMEOUT):
        out = await task
    assert out.status == "acknowledged"
    assert out.acknowledged_by == e.operator_id
    assert out.acknowledged_at == first.acknowledged_at


async def test_open_for_seconds_and_server_time(client: httpx.AsyncClient) -> None:
    e = await _env()
    raised = datetime.now(UTC) - timedelta(hours=2)
    a = await _raise(e.tenant, device=e.device, now=raised)
    body = await _get(client, e, a)
    server = datetime.fromisoformat(body["serverTime"])
    assert abs((server - datetime.now(UTC)).total_seconds()) < 60
    assert 7200 <= body["openForSeconds"] < 7260
    await _post(client, e, a, "clear")
    stopped = (await _get(client, e, a))["openForSeconds"]
    assert 7200 <= stopped < 7260
    await asyncio.sleep(1.1)
    assert (await _get(client, e, a))["openForSeconds"] == stopped  # fixed at the clear time


@pytest.mark.parametrize("bad", ["status=nope", "severity=nope", "kind=nope", "deviceId=x"])
async def test_list_rejects_bad_filters(client: httpx.AsyncClient, bad: str) -> None:
    e = await _env()
    r = await client.get(f"{URL}?{bad}", headers=e.viewer)
    assert r.status_code == 422


@pytest.mark.parametrize("name", ["from", "to"])
@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
async def test_extreme_range_bounds_are_400(
    client: httpx.AsyncClient, name: str, value: str
) -> None:
    e = await _env()
    r = await client.get(URL, params={name: value}, headers=e.viewer)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_range"


@pytest.mark.parametrize("notes", ["door\x00repair", "door \ud800 repair"])
async def test_notes_must_be_storable_text_422(client: httpx.AsyncClient, notes: str) -> None:
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    for action, body in (
        ("acknowledge", {"notes": notes}),
        ("shelve", {"until": _until(1), "notes": notes}),
        ("clear", {"notes": notes}),
    ):
        r = await client.post(
            f"{URL}/{a}/{action}",
            content=json.dumps(body),
            headers={**e.operator, "content-type": "application/json"},
        )
        assert r.status_code == 422, (action, r.text)
    got = await _get(client, e, a)
    assert (got["status"], got["notes"]) == ("active", None)


async def test_service_key_with_stored_write_scope_still_403(client: httpx.AsyncClient) -> None:
    """The scopes a key carries are cut to what a key may hold, whatever the row says."""
    e = await _env()
    a = await _raise(e.tenant, device=e.device)
    _, key = await make_service_key(e.tenant, scopes=("alarms:read", "alarms:write"))
    headers = {"Authorization": f"Bearer {key}"}
    assert (await client.get(URL, headers=headers)).status_code == 200
    for action, body in (
        ("acknowledge", None),
        ("shelve", {"until": _until(1)}),
        ("unshelve", None),
        ("clear", None),
    ):
        r = await _post(client, e, a, action, body, headers=headers)
        assert r.status_code == 403, action
    assert (await _get(client, e, a))["status"] == "active"
