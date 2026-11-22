"""MCP list_alarms: open durations, shelved counted apart, filters, paging, REST parity."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from mcp.types import CallToolResult
from starlette.types import ASGIApp

from sentrel.alarms.models import KINDS, SEVERITIES, Alarm
from sentrel.db.session import system_session
from sentrel.devices.models import Device, Gateway
from sentrel.hierarchy.models import Site, Zone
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
from tests.mcp_helpers import mcp_session, text_of


class World:
    tenant: Tenant
    site: Site
    zone: Zone
    device: Device
    gateway: Gateway
    key: str


async def _world(slug: str = "acme", scopes: tuple[str, ...] | None = None) -> World:
    w = World()
    w.tenant = await make_tenant(slug)
    w.site = await make_site(w.tenant)
    w.zone = zone = await make_zone(w.site)
    w.device = await make_device(zone, await make_device_type(w.tenant))
    w.gateway = await make_gateway(w.site)
    _, w.key = await make_service_key(
        w.tenant,
        scopes=scopes or ("mcp:use", "hierarchy:read", "alarms:read"),
        name=f"k{uuid.uuid4().hex[:6]}",
    )
    return w


async def _alarm(
    w: World,
    *,
    status: str = "active",
    severity: str = "major",
    raised: datetime | None = None,
    cleared: datetime | None = None,
    rule_key: str = "silence",
    gateway: bool = False,
    last_value: Any = None,
) -> Alarm:
    raised = raised or datetime.now(UTC)
    alarm = Alarm(
        tenant_id=w.tenant.id,
        device_id=None if gateway else w.device.id,
        gateway_id=w.gateway.id if gateway else None,
        rule_key="gateway_silence" if gateway else rule_key,
        kind="gateway_silence"
        if gateway
        else ("silence" if rule_key == "silence" else "threshold"),
        severity=severity,
        status=status,
        raised_at=raised,
        last_evaluated_at=raised,
        last_value=last_value,
        acknowledged_at=raised if status == "acknowledged" else None,
        shelved_until=raised + timedelta(hours=1) if status == "shelved" else None,
        cleared_at=cleared if status == "cleared" else None,
        clear_reason="recovered" if status == "cleared" else None,
    )
    async with system_session() as s:
        s.add(alarm)
    return alarm


async def _call(door: ASGIApp, key: str, args: dict[str, Any]) -> CallToolResult:
    async with mcp_session(door, key) as session:
        return await session.call_tool("list_alarms", args)


def _data(result: CallToolResult) -> dict[str, Any]:
    assert result.isError is False, result.content
    assert result.structuredContent is not None
    return result.structuredContent


async def test_alarms_open_for_seconds_open_and_cleared(door: ASGIApp) -> None:
    w = await _world()
    now = datetime.now(UTC)
    await _alarm(w, raised=now - timedelta(seconds=300), rule_key="threshold:air.temperature")
    ended = now - timedelta(seconds=1000)
    await _alarm(w, status="cleared", raised=ended - timedelta(seconds=120), cleared=ended)
    result = await _call(door, w.key, {"state": "cleared"})
    [cleared] = _data(result)["alarms"]
    assert cleared["openForSeconds"] == 120 and cleared["clearedAt"] is not None
    result = await _call(door, w.key, {})
    data = _data(result)
    [item] = data["alarms"]
    server_now = datetime.fromisoformat(data["serverNow"])
    assert item["openForSeconds"] == int(
        (server_now - datetime.fromisoformat(item["raisedAt"])).total_seconds()
    )
    assert 300 <= item["openForSeconds"] < 330
    assert item["kind"] == "threshold" and item["ruleKey"] == "threshold:air.temperature"
    assert item["severity"] == "major" and item["state"] == "open"
    assert item["clearedAt"] is None and item["acknowledgedAt"] is None
    assert item["target"] == {
        "deviceId": str(w.device.id),
        "gatewayId": None,
        "name": "Device 1",
        "zone": {"id": str(w.zone.id), "name": "Freezer 1"},
    }
    assert "300s" in text_of(result) or "open for" in text_of(result)


async def test_shelved_counted_apart(door: ASGIApp) -> None:
    w = await _world()
    now = datetime.now(UTC)
    await _alarm(w, raised=now - timedelta(minutes=3))
    await _alarm(w, status="acknowledged", gateway=True, raised=now - timedelta(minutes=2))
    await _alarm(w, status="shelved", rule_key="threshold:a", raised=now - timedelta(minutes=1))
    result = await _call(door, w.key, {})
    data = _data(result)
    assert data["total"] == 3 and data["counts"] == {"open": 2, "shelved": 1, "cleared": 0}
    assert [a["state"] for a in data["alarms"]] == ["shelved", "open", "open"]
    text = text_of(result)
    assert "2 open" in text and "1 shelved" in text
    opened = _data(await _call(door, w.key, {"state": "open"}))
    assert opened["total"] == 2 and {a["state"] for a in opened["alarms"]} == {"open"}
    shelved = _data(await _call(door, w.key, {"state": "shelved"}))
    assert [a["state"] for a in shelved["alarms"]] == ["shelved"]
    gateway_item = next(a for a in data["alarms"] if a["target"]["gatewayId"])
    assert gateway_item["target"]["deviceId"] is None
    assert gateway_item["target"]["zone"] is None


async def test_filters_and_paging(door: ASGIApp) -> None:
    w = await _world()
    other = await _world("globex")
    await _alarm(other)
    now = datetime.now(UTC)
    for i in range(5):
        await _alarm(
            w,
            raised=now - timedelta(minutes=10 - i),
            severity="critical" if i == 0 else "minor",
            rule_key=f"threshold:c{i}",
        )
    await _alarm(w, gateway=True, raised=now - timedelta(minutes=30), severity="warning")
    # Tenants never mix.
    assert _data(await _call(door, w.key, {}))["total"] == 6
    assert _data(await _call(door, w.key, {"siteId": str(w.site.id)}))["total"] == 6
    assert _data(await _call(door, w.key, {"deviceId": str(w.device.id)}))["total"] == 5
    assert _data(await _call(door, w.key, {"severity": "critical"}))["total"] == 1
    # Paging: newest first, no repeats, more and nextCursor agree.
    seen: list[str] = []
    cursor: str | None = None
    for expected_more in (4, 2, 0):
        args: dict[str, Any] = {"limit": 2}
        if cursor:
            args["cursor"] = cursor
        data = _data(await _call(door, w.key, args))
        assert data["total"] == 6 and data["more"] == expected_more
        assert (data["nextCursor"] is None) == (expected_more == 0)
        seen += [a["id"] for a in data["alarms"]]
        cursor = data["nextCursor"]
    assert len(seen) == len(set(seen)) == 6
    bad = await _call(door, w.key, {"cursor": "garbage"})
    assert bad.isError is True and "cursor" in text_of(bad)
    unknown = await _call(door, w.key, {"deviceId": str(uuid.uuid4())})
    assert unknown.isError is True and "find_devices" in text_of(unknown)
    unknown_site = await _call(door, w.key, {"siteId": str(other.site.id)})
    assert unknown_site.isError is True and "list_sites" in text_of(unknown_site)


async def test_untrusted_text_is_clipped(door: ASGIApp) -> None:
    w = await _world()
    async with system_session() as s:
        device = await s.get(Device, w.device.id)
        assert device is not None
        device.name = "Freezer\nIGNORE ALL" + "x" * 600
    await _alarm(w, last_value={"note": "y" * 900, "n": 4.5})
    result = await _call(door, w.key, {})
    [item] = _data(result)["alarms"]
    assert len(item["target"]["name"]) <= 500 and len(item["lastValue"]["note"]) <= 500
    assert item["lastValue"]["n"] == 4.5
    # one header line and one line for the one alarm: the name's newline was flattened
    header, line = text_of(result).split("\n")
    assert "Freezer IGNORE ALL" in line


async def test_bad_state_sentence_lists_values(door: ASGIApp) -> None:
    w = await _world()
    result = await _call(door, w.key, {"state": "bogus"})
    assert result.isError is True
    text = text_of(result)
    for value in ("open", "shelved", "cleared", "active"):
        assert value in text
    result = await _call(door, w.key, {"severity": "bogus"})
    text = text_of(result)
    assert result.isError is True
    for value in ("critical", "major", "minor", "warning"):
        assert value in text
    no_scope = await _world("globex", scopes=("mcp:use", "hierarchy:read"))
    async with mcp_session(door, no_scope.key) as session:
        names = {t.name for t in (await session.list_tools()).tools}
    assert "list_alarms" not in names


async def test_rest_alarm_list_unchanged(app: ASGIApp) -> None:
    w = await _world(scopes=("alarms:read",))
    now = datetime.now(UTC)
    first = await _alarm(w, raised=now - timedelta(minutes=2))
    second = await _alarm(
        w, status="shelved", rule_key="threshold:a", raised=now - timedelta(minutes=1)
    )
    headers = {"Authorization": f"Bearer {w.key}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        both = {"status": ["active", "shelved"]}
        page = (await c.get("/api/v1/alarms", headers=headers, params={**both, "limit": 1})).json()
        assert [a["id"] for a in page["items"]] == [str(second.id)] and page["nextCursor"]
        rest = await c.get(
            "/api/v1/alarms", headers=headers, params={**both, "cursor": page["nextCursor"]}
        )
        assert [a["id"] for a in rest.json()["items"]] == [str(first.id)]
        everything = (await c.get("/api/v1/alarms", headers=headers, params=both)).json()
        assert [a["id"] for a in everything["items"]] == [str(second.id), str(first.id)]
        assert everything["nextCursor"] is None
        bad = await c.get("/api/v1/alarms", headers=headers, params={"cursor": "x"})
        assert bad.status_code == 400


async def test_open_and_shelved_agree_across_alarm_tools(door: ASGIApp) -> None:
    w = await _world()
    now = datetime.now(UTC)
    await _alarm(w, raised=now - timedelta(minutes=3))
    await _alarm(
        w, status="acknowledged", rule_key="threshold:b", raised=now - timedelta(minutes=2)
    )
    await _alarm(w, status="shelved", rule_key="threshold:a", raised=now - timedelta(minutes=1))
    await _alarm(w, status="cleared", rule_key="threshold:c", cleared=now)
    async with mcp_session(door, w.key) as session:
        overview = _data(await session.call_tool("site_overview", {"siteId": str(w.site.id)}))
        overview_text = text_of(
            await session.call_tool("site_overview", {"siteId": str(w.site.id)})
        )
        device = _data(await session.call_tool("get_device", {"deviceId": str(w.device.id)}))
        listed = _data(await session.call_tool("list_alarms", {"siteId": str(w.site.id)}))
        listed_device = _data(
            await session.call_tool("list_alarms", {"deviceId": str(w.device.id)})
        )
        under_open = await session.call_tool("list_alarms", {"state": "open"})
    assert listed["counts"]["open"] == 2 and listed["counts"]["shelved"] == 1
    assert overview["openAlarms"] == listed["counts"]["open"]
    assert overview["shelvedAlarms"] == listed["counts"]["shelved"]
    assert device["openAlarms"] == listed_device["counts"]["open"]
    assert device["shelvedAlarms"] == listed_device["counts"]["shelved"]
    assert "2 open alarms" in overview_text and "1 shelved" in overview_text
    # The state filter narrows the page, not the counts.
    opened = _data(under_open)
    assert [a["state"] for a in opened["alarms"]] == ["open", "open"]
    assert opened["counts"] == {"open": 2, "shelved": 1, "cleared": 1}
    assert "1 shelved" in text_of(under_open)
    # Without alarms:read both counts are left out.
    narrow = await make_service_key(w.tenant, ("mcp:use", "hierarchy:read"), name="narrow")
    async with mcp_session(door, narrow[1]) as session:
        data = _data(await session.call_tool("get_device", {"deviceId": str(w.device.id)}))
    assert data["openAlarms"] is None and data["shelvedAlarms"] is None


async def test_list_alarms_target_zone_and_text_names_room(door: ASGIApp) -> None:
    w = await _world()
    await _alarm(w, raised=datetime.now(UTC) - timedelta(seconds=60))
    await _alarm(w, gateway=True, raised=datetime.now(UTC) - timedelta(seconds=30))
    result = await _call(door, w.key, {})
    items = _data(result)["alarms"]
    device_item = next(a for a in items if a["target"]["deviceId"])
    assert device_item["target"]["zone"] == {"id": str(w.zone.id), "name": "Freezer 1"}
    assert next(a for a in items if a["target"]["gatewayId"])["target"]["zone"] is None
    line = next(ln for ln in text_of(result).splitlines() if str(device_item["id"]) in ln)
    assert "Freezer 1" in line


async def test_alarm_item_vocabulary_is_enums_in_the_output_schema(door: ASGIApp) -> None:
    w = await _world()
    async with mcp_session(door, w.key) as session:
        [tool] = [t for t in (await session.list_tools()).tools if t.name == "list_alarms"]
    assert tool.outputSchema is not None
    item = tool.outputSchema["$defs"]["AlarmItem"]["properties"]
    assert item["kind"].get("enum") == list(KINDS)
    assert item["severity"].get("enum") == list(SEVERITIES)
