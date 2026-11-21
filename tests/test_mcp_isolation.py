"""MCP isolation: one tenant's key never reaches another tenant's rows through any tool."""

import logging
import traceback
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest
from starlette.types import ASGIApp

from sentrel.alarms.models import Alarm
from sentrel.db.session import system_session
from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.tenancy.models import Tenant
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_zone,
)
from tests.mcp_helpers import mcp_session, text_of

SCOPES = ("mcp:use", "hierarchy:read", "telemetry:read", "alarms:read")
SINCE = "2026-11-01T00:00:00Z"


class World:
    site: Site
    zone: Zone
    device: Device
    alarm: Alarm
    key: str


async def _world(slug: str, name: str) -> World:
    w = World()
    tenant = await make_tenant(slug)
    w.site = await make_site(tenant, f"{slug}-site", f"{name} Site")
    w.zone = await make_zone(w.site, f"{name} Zone")
    w.device = await make_device(w.zone, await make_device_type(tenant))
    now = datetime.now(UTC)
    w.alarm = Alarm(
        tenant_id=tenant.id,
        device_id=w.device.id,
        rule_key="silence",
        kind="silence",
        severity="major",
        raised_at=now,
        last_evaluated_at=now,
    )
    async with system_session() as s:
        s.add(w.alarm)
    _, w.key = await make_service_key(tenant, scopes=SCOPES, name=f"k{uuid.uuid4().hex[:6]}")
    return w


class Ids(NamedTuple):
    site: str
    zone: str
    device: str


# Each case: the tool and its arguments built from one set of ids.
CASES: list[tuple[str, str, Callable[[Ids], dict[str, Any]]]] = [
    ("site_overview", "siteId", lambda i: {"siteId": i.site}),
    ("list_zones", "siteId", lambda i: {"siteId": i.site}),
    ("find_devices", "siteId", lambda i: {"siteId": i.site}),
    ("find_devices", "zoneId", lambda i: {"zoneId": i.zone}),
    ("get_device", "deviceId", lambda i: {"deviceId": i.device}),
    ("latest_readings", "deviceIds", lambda i: {"deviceIds": [i.device]}),
    ("reading_history", "deviceId", lambda i: {"deviceId": i.device, "keys": ["a"], "from": SINCE}),
    ("list_alarms", "siteId", lambda i: {"siteId": i.site}),
    ("list_alarms", "deviceId", lambda i: {"deviceId": i.device}),
]


@pytest.mark.parametrize(
    ("tool", "build"), [pytest.param(t, f, id=f"{t}-{arg}") for t, arg, f in CASES]
)
async def test_every_tool_with_other_tenant_ids_reads_not_found(
    door: ASGIApp, tool: str, build: Callable[[Ids], dict[str, Any]]
) -> None:
    a = await _world("alpha", "Alpha")
    b = await _world("bravo", "Bravo")
    nowhere = Ids(str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()))
    async with mcp_session(door, a.key) as session:
        foreign = await session.call_tool(
            tool, build(Ids(str(b.site.id), str(b.zone.id), str(b.device.id)))
        )
        missing = await session.call_tool(tool, build(nowhere))
    shown = text_of(foreign) + repr(foreign.structuredContent)
    assert "Bravo" not in shown and str(b.alarm.id) not in shown
    # the other tenant's id reads exactly as an id that exists nowhere
    assert foreign.isError == missing.isError
    if foreign.isError:
        assert text_of(foreign) == text_of(missing)
    else:
        data = foreign.structuredContent or {}
        assert all(
            v == [] for v in data.values() if isinstance(v, list) and v is not data.get("notFound")
        )
        assert data.get("total", 0) == 0
        if tool == "latest_readings":
            assert data["notFound"] == [str(b.device.id)]


async def test_counts_and_totals_never_include_other_tenant(door: ASGIApp) -> None:
    a = await _world("alpha", "Alpha")
    b = await _world("bravo", "Bravo")
    async with mcp_session(door, a.key) as session:
        sites = await session.call_tool("list_sites", {})
        overview = await session.call_tool("site_overview", {"siteId": str(a.site.id)})
        devices = await session.call_tool("find_devices", {})
        alarms = await session.call_tool("list_alarms", {})
        latest = await session.call_tool(
            "latest_readings", {"deviceIds": [str(a.device.id), str(b.device.id)]}
        )
    for result in (sites, overview, devices, alarms, latest):
        assert result.isError is False, result.content
        assert "Bravo" not in repr(result.structuredContent) + text_of(result)
        assert str(b.device.id) not in repr(result.structuredContent).replace(
            f"'notFound': ['{b.device.id}']", ""
        )
    assert (sites.structuredContent or {})["total"] == 1
    assert (devices.structuredContent or {})["total"] == 1
    alarm_data = alarms.structuredContent or {}
    assert alarm_data["total"] == 1 and alarm_data["counts"] == {
        "open": 1,
        "shelved": 0,
        "cleared": 0,
    }
    assert (latest.structuredContent or {})["notFound"] == [str(b.device.id)]


@pytest.fixture
def mcp_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """caplog's handler sits on the root logger; sentrel.mcp does not propagate to it."""
    log = logging.getLogger("sentrel.mcp")
    log.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="sentrel.mcp")
    yield caplog
    log.removeHandler(caplog.handler)


def _calls(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("mcp tool call")]


async def test_unexpected_exception_is_generic_sentence_and_logged(
    door: ASGIApp, monkeypatch: pytest.MonkeyPatch, mcp_log: pytest.LogCaptureFixture
) -> None:
    a = await _world("alpha", "Alpha")

    @asynccontextmanager
    async def broken(tenant_id: uuid.UUID) -> AsyncIterator[Any]:
        class Db:
            async def execute(self, *_: Any, **__: Any) -> Any:
                raise RuntimeError("secret internal detail")

        yield Db()

    monkeypatch.setattr("sentrel.mcp.server.tenant_session", broken)
    async with mcp_session(door, a.key) as session:
        result = await session.call_tool("list_sites", {})
    assert result.isError is True
    assert text_of(result) == (
        "Something went wrong on the server; try again or ask an administrator."
    )
    failures = [r for r in mcp_log.records if r.levelno == logging.ERROR]
    assert len(failures) == 1 and failures[0].exc_info is not None
    assert "secret internal detail" in "".join(traceback.format_exception(*failures[0].exc_info))
    [call] = _calls(mcp_log)
    assert call.outcome == "error"  # type: ignore[attr-defined]


async def test_one_log_line_per_call_without_arguments(
    door: ASGIApp, mcp_log: pytest.LogCaptureFixture
) -> None:
    a = await _world("alpha", "Alpha")
    async with system_session() as s:
        tenant = await s.get(Tenant, a.site.tenant_id)
    assert tenant is not None
    narrow = await make_service_key(tenant, scopes=("mcp:use", "hierarchy:read"), name="narrow")
    async with mcp_session(door, a.key) as session:
        await session.call_tool("get_device", {"deviceId": str(a.device.id)})
        await session.call_tool("get_device", {"deviceId": str(uuid.uuid4())})
        await session.call_tool("get_device", {"deviceId": "not-a-uuid-SECRETARG"})
    async with mcp_session(door, narrow[1]) as session:
        await session.call_tool("list_alarms", {"siteId": str(a.site.id)})
    records = _calls(mcp_log)
    assert [r.outcome for r in records] == ["ok", "tool_error", "tool_error", "denied"]  # type: ignore[attr-defined]
    for record in records:
        assert record.tool in {"get_device", "list_alarms"}  # type: ignore[attr-defined]
        assert record.tenant == str(a.site.tenant_id)  # type: ignore[attr-defined]
        assert record.principal and isinstance(record.ms, int)  # type: ignore[attr-defined]
    assert records[3].principal == str(narrow[0].id)  # type: ignore[attr-defined]
    logged = mcp_log.text
    for argument in (str(a.device.id), str(a.site.id), "SECRETARG", "Alpha"):
        assert argument not in logged
