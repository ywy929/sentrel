"""The site status route: the table's one read, agreeing with the MCP tools by construction."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult
from sqlalchemy import select, update
from starlette.types import ASGIApp

from sentrel.alarms import silence
from sentrel.alarms.models import Alarm
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.hierarchy import routes_status
from sentrel.hierarchy.models import Site, Zone
from sentrel.mcp.tools import alarms as mcp_alarms
from sentrel.mcp.tools import hierarchy as mcp_hierarchy
from sentrel.tenancy.models import Tenant
from tests.factories import (
    make_device,
    make_device_type,
    make_gateway,
    make_service_key,
    make_site,
    make_tenant,
    make_zone,
)
from tests.mcp_helpers import mcp_session
from tests.test_alarm_sweep import NOW, _ago, _device, _gateway, _heard, _seen, _world
from tests.test_feed_suppression import VENDOR_SILENT, _markers, _vendor_gateway

API = "/api/v1"
SCOPES = ("mcp:use", "hierarchy:read", "alarms:read", "telemetry:read")


def _url(site: Site) -> str:
    return f"{API}/sites/{site.id}/status"


async def _key(tenant: Tenant, scopes: tuple[str, ...] = SCOPES) -> dict[str, str]:
    _, key = await make_service_key(tenant, scopes=scopes, name=f"k{uuid.uuid4().hex[:6]}")
    return {"Authorization": f"Bearer {key}"}


async def _alarm(
    tenant: Tenant,
    device: Device,
    *,
    status: str = "active",
    raised: datetime,
    last_value: Any = None,
) -> Alarm:
    alarm = Alarm(
        tenant_id=tenant.id,
        device_id=device.id,
        rule_key="threshold:too_warm",
        kind="threshold",
        severity="major",
        status=status,
        raised_at=raised,
        last_evaluated_at=raised,
        last_value=last_value,
        shelved_until=raised + timedelta(hours=1) if status == "shelved" else None,
        cleared_at=raised + timedelta(seconds=5) if status == "cleared" else None,
        clear_reason="recovered" if status == "cleared" else None,
    )
    async with system_session() as s:
        s.add(alarm)
    return alarm


async def test_status_devices_and_alarms_shape(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    dtype = await make_device_type(tenant)
    back = await make_zone(site, "Back room")
    front = await make_zone(site, "Front room")
    # Aardvark sorts first by name but last by zone, so the two orders differ
    d_front = await make_device(front, dtype, "f-1", "Aardvark")
    d_back_b = await make_device(back, dtype, "b-2", "Bravo")
    d_back_a = await make_device(back, dtype, "b-1", "Alpha")
    await _seen(d_back_a, datetime.now(UTC) - timedelta(seconds=30))
    now = datetime.now(UTC)
    await _alarm(tenant, d_back_a, raised=now - timedelta(seconds=300), last_value={"v": 9})
    await _alarm(tenant, d_back_b, status="shelved", raised=now - timedelta(seconds=100))
    await _alarm(tenant, d_front, status="cleared", raised=now - timedelta(seconds=900))

    response = await client.get(_url(site), headers=await _key(tenant))
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"serverNow", "site", "devices", "alarms", "truncated"}
    assert body["site"] == {"id": str(site.id), "name": site.name, "timezone": site.timezone}
    assert body["truncated"] is False
    assert [d["name"] for d in body["devices"]] == ["Alpha", "Bravo", "Aardvark"]
    first = body["devices"][0]
    assert set(first) == {
        "id",
        "name",
        "externalId",
        "zone",
        "type",
        "inService",
        "lastReportAt",
        "secondsSinceLastReport",
        "liveness",
        "livenessReason",
        "typeId",
        "plan",
        "flags",
        "intervalSeconds",
        "thresholdSeconds",
        "thresholdFrom",
        "consecutivePullFailures",
    }
    assert first["zone"] == {"id": str(back.id), "name": "Back room"}
    assert first["type"] == dtype.name and first["externalId"] == "b-1"
    assert first["inService"] is True and first["secondsSinceLastReport"] is not None
    assert body["devices"][1]["liveness"] == "unknown"
    assert body["devices"][1]["livenessReason"] in {"no_expected_interval", "never_reported"}
    # open and shelved only, newest raised first
    assert [a["state"] for a in body["alarms"]] == ["shelved", "open"]
    alarm = body["alarms"][1]
    assert set(alarm) == {
        "id",
        "ruleKey",
        "severity",
        "state",
        "raisedAt",
        "openForSeconds",
        "device",
        "zone",
        "lastValue",
    }
    assert alarm["ruleKey"] == "threshold:too_warm" and alarm["lastValue"] == {"v": 9}
    assert alarm["device"] == {"id": str(d_back_a.id), "name": "Alpha"}
    assert alarm["zone"] == {"id": str(back.id), "name": "Back room"}
    assert 300 <= alarm["openForSeconds"] < 330


async def test_status_scopes_and_other_tenant(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    other = await make_tenant("borealis")
    for scopes in (
        ("hierarchy:read", "telemetry:read"),
        ("hierarchy:read", "alarms:read"),
        ("alarms:read", "telemetry:read"),
    ):
        response = await client.get(_url(site), headers=await _key(tenant, scopes))
        assert response.status_code == 403, scopes
    assert (await client.get(_url(site))).status_code == 401
    assert (await client.get(_url(site), headers=await _key(other))).status_code == 404


async def test_status_other_tenant_site_404(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    other = await make_tenant("borealis")
    site_b = await make_site(other)
    zone_b = await make_zone(site_b)
    await make_device(zone_b, await make_device_type(other))
    assert (await client.get(_url(site_b), headers=await _key(tenant))).status_code == 404
    missing = f"{API}/sites/{uuid.uuid4()}/status"
    assert (await client.get(missing, headers=await _key(tenant))).status_code == 404


async def test_status_truncates_devices_at_500(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes_status, "DEVICE_CAP", 2)
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    zone = await make_zone(site)
    dtype = await make_device_type(tenant)
    for n in range(3):
        await make_device(zone, dtype, f"d-{n}", f"Dev {n}")
    body = (await client.get(_url(site), headers=await _key(tenant))).json()
    assert [d["name"] for d in body["devices"]] == ["Dev 0", "Dev 1"]
    assert body["truncated"] is True
    assert routes_status.DEVICE_CAP == 2


def _freeze(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setattr(routes_status, "server_now", lambda: at)
    monkeypatch.setattr(mcp_alarms, "server_now", lambda: at)
    monkeypatch.setattr(mcp_hierarchy, "server_now", lambda: at)


async def _tool(door: ASGIApp, key: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with mcp_session(door, key) as session:
        result: CallToolResult = await session.call_tool(name, args)
    assert result.isError is False, result.content
    assert result.structuredContent is not None
    return result.structuredContent


async def test_status_matches_mcp_liveness_and_alarm_durations(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    _freeze(monkeypatch, now)
    w = await _world()
    quiet, fresh, off = await _device(w, 1), await _device(w, 2), await _device(w, 3)
    await _seen(quiet, now - timedelta(seconds=500))
    await _seen(fresh, now - timedelta(seconds=10))
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == off.id).values(in_service=False))
    await _alarm(w.tenant, quiet, raised=now - timedelta(seconds=250))
    await _alarm(w.tenant, fresh, status="shelved", raised=now - timedelta(seconds=40))
    site_id = (await _site_of(w)).id
    headers = await _key(w.tenant)
    key = headers["Authorization"].removeprefix("Bearer ")

    transport = httpx.ASGITransport(app=door)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        body = (await c.get(f"{API}/sites/{site_id}/status", headers=headers)).json()
    found = await _tool(door, key, "find_devices", {"siteId": str(site_id)})
    mcp_alarm_list = await _tool(door, key, "list_alarms", {"siteId": str(site_id)})

    assert body["serverNow"] == found["serverNow"] == mcp_alarm_list["serverNow"]
    table = {
        d["id"]: (d["liveness"], d["livenessReason"], d["secondsSinceLastReport"])
        for d in body["devices"]
    }
    tool = {
        d["id"]: (d["liveness"], d["livenessReason"], d["secondsSinceLastReport"])
        for d in found["devices"]
    }
    assert table == tool and len(table) == 3
    assert table[str(quiet.id)][0] == "silent" and table[str(off.id)][1] == "out_of_service"
    durations = {a["id"]: (a["state"], a["openForSeconds"]) for a in body["alarms"]}
    expected = {a["id"]: (a["state"], a["openForSeconds"]) for a in mcp_alarm_list["alarms"]}
    assert durations == expected and sorted(v[1] for v in durations.values()) == [40, 250]


async def _site_of(w: Any) -> Site:
    async with system_session() as s:
        return (
            await s.execute(
                select(Site).join(Zone, Zone.site_id == Site.id).where(Zone.id == w.zone.id)
            )
        ).scalar_one()


async def test_differential_liveness_against_sweep(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the table and find_devices call silent is exactly what the sweep alarms on."""
    _freeze(monkeypatch, NOW)
    w = await _world()
    reporting = await _device(w, 1)
    silent = await _device(w, 2)
    await _seen(reporting, _ago(10))
    await _seen(silent, _ago(500))
    off = await _device(w, 3)
    await _seen(off, _ago(500))
    async with system_session() as s:
        await s.execute(update(Device).where(Device.id == off.id).values(in_service=False))
    # behind a physical gateway nothing has been heard from
    gateway = await _gateway(w)
    behind = await _device(w, 4, gateway)
    await _seen(behind, _ago(500))
    await _heard(gateway, _ago(1000))
    # behind a vendor feed that is down
    feed, _ = await _vendor_gateway(w)
    await _markers(feed, consecutive_pull_failures=5)
    fed = await _device(w, 5, feed)
    await _seen(fed, _ago(VENDOR_SILENT))

    await silence.sweep_tenant(w.tenant.id, NOW)
    async with system_session() as s:
        alarmed = set(
            (
                await s.scalars(
                    select(Alarm.device_id).where(
                        Alarm.kind == "silence", Alarm.status != "cleared"
                    )
                )
            ).all()
        )
    assert alarmed == {silent.id}

    site_id = (await _site_of(w)).id
    headers = await _key(w.tenant)
    transport = httpx.ASGITransport(app=door)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        body = (await c.get(f"{API}/sites/{site_id}/status", headers=headers)).json()
    by_id = {d["id"]: d for d in body["devices"]}
    silent_in_table = {uuid.UUID(i) for i, d in by_id.items() if d["liveness"] == "silent"}
    found = await _tool(
        door,
        headers["Authorization"].removeprefix("Bearer "),
        "find_devices",
        {"siteId": str(site_id), "liveness": "silent"},
    )
    silent_in_tool = {uuid.UUID(d["id"]) for d in found["devices"]}
    assert silent_in_table == silent_in_tool == alarmed
    assert by_id[str(behind.id)]["livenessReason"] == "gateway_silent"
    assert by_id[str(fed.id)]["livenessReason"] == "feed_down"
    assert by_id[str(off.id)]["livenessReason"] == "out_of_service"
    assert by_id[str(reporting.id)]["liveness"] == "reporting"


async def test_gateway_alarm_has_no_device_or_zone(client: httpx.AsyncClient) -> None:
    tenant = await make_tenant("acme")
    site = await make_site(tenant)
    gateway = await make_gateway(site)
    now = datetime.now(UTC)
    alarm = Alarm(
        tenant_id=tenant.id,
        gateway_id=gateway.id,
        rule_key="gateway_silence",
        kind="gateway_silence",
        severity="major",
        status="active",
        raised_at=now - timedelta(seconds=60),
        last_evaluated_at=now,
    )
    async with system_session() as s:
        s.add(alarm)
    body = (await client.get(_url(site), headers=await _key(tenant))).json()
    [item] = body["alarms"]
    assert item["device"] is None and item["zone"] is None
    assert json.dumps(body)  # serialisable


async def _raise(tenant: Tenant, *, status: str = "active", **target: Any) -> None:
    """A silence-family alarm on ``device_id`` or ``gateway_id``, in the given status."""
    kind = "silence" if "device_id" in target else "gateway_silence"
    now = datetime.now(UTC)
    async with system_session() as s:
        s.add(
            Alarm(
                tenant_id=tenant.id,
                rule_key=kind,
                kind=kind,
                severity="minor",
                status=status,
                raised_at=now - timedelta(seconds=120),
                last_evaluated_at=now,
                acknowledged_at=now if status == "acknowledged" else None,
                shelved_until=now + timedelta(hours=1) if status == "shelved" else None,
                cleared_at=now if status == "cleared" else None,
                clear_reason="recovered" if status == "cleared" else None,
                **target,
            )
        )


async def test_alarm_counts_agree_across_surfaces(door: ASGIApp) -> None:
    """Open and shelved counts are one number on every surface, edge rows included: a shelved
    silence alarm, a gateway-only alarm and a soft-deleted device that still has an alarm."""
    tenant = await make_tenant("acme")
    site = await make_site(tenant, "depot-west", "Depot West")
    elsewhere = await make_site(tenant, "depot-east", "Depot East")
    dtype = await make_device_type(tenant)
    zone = await make_zone(site, "Cold store")
    hot = await make_device(zone, dtype, "c-1", "Coldprobe One")
    await _alarm(tenant, hot, raised=datetime.now(UTC) - timedelta(seconds=60))
    acked = await make_device(zone, dtype, "c-2", "Coldprobe Two")
    await _raise(tenant, device_id=acked.id, status="acknowledged")
    shelved = await make_device(zone, dtype, "c-3", "Coldprobe Three")
    await _raise(tenant, device_id=shelved.id, status="shelved")
    await _raise(tenant, gateway_id=(await make_gateway(site, "Roof gateway")).id)
    gone = await make_device(zone, dtype, "c-4", "Coldprobe Four")
    await _raise(tenant, device_id=gone.id)
    async with system_session() as s:
        await s.execute(
            update(Device).where(Device.id == gone.id).values(deleted_at=datetime.now(UTC))
        )
    cleared = await make_device(zone, dtype, "c-5", "Coldprobe Five")
    await _raise(tenant, device_id=cleared.id, status="cleared")
    far = await make_device(await make_zone(elsewhere, "Far store"), dtype, "f-1", "Farprobe")
    await _raise(tenant, device_id=far.id)

    headers = await _key(tenant)
    key = headers["Authorization"].removeprefix("Bearer ")
    transport = httpx.ASGITransport(app=door)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        summary = (await c.get(f"{API}/alarms/summary?siteId={site.id}", headers=headers)).json()
        status = (await c.get(_url(site), headers=headers)).json()
    overview = await _tool(door, key, "site_overview", {"siteId": str(site.id)})
    listed = await _tool(door, key, "list_alarms", {"siteId": str(site.id)})

    states = [a["state"] for a in status["alarms"]]
    counts = {
        "site_overview": (overview["openAlarms"], overview["shelvedAlarms"]),
        "list_alarms": (listed["counts"]["open"], listed["counts"]["shelved"]),
        "summary": (
            summary["open"]["active"] + summary["open"]["acknowledged"],
            summary["shelved"],
        ),
        "status": (states.count("open"), states.count("shelved")),
    }
    # open: the threshold, the acknowledged one, the gateway's and the deleted device's
    assert counts == dict.fromkeys(counts, (4, 1)), counts
