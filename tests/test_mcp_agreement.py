"""Every tool's text block states only facts that its structured content also carries."""

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp.types import CallToolResult
from sqlalchemy import update
from starlette.types import ASGIApp

from sentrel.alarms.models import Alarm
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.telemetry.ingest import Sample, ingest_samples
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
CHANNELS: list[dict[str, object]] = [
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "door.open", "dataType": "boolean", "unit": None},
]

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# An ISO 8601 time, compared as one token, not as the numbers it is made of.
_TIME = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
_WHOLE = re.compile(f"{_UUID}|{_TIME}")
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")


class World:
    site: Site
    zone: Zone
    device: Device
    key: str
    now: datetime


async def _world() -> World:
    w = World()
    w.now = datetime.now(UTC).replace(microsecond=0)
    tenant = await make_tenant("acme")
    w.site = await make_site(tenant, "depot-north", "Depot North")
    w.zone = await make_zone(w.site, "Freezer Alpha")
    chiller = await make_zone(w.site, "Chiller Beta")
    kind = await make_device_type(tenant, "Probe", channels=CHANNELS)
    async with system_session() as s:
        await s.execute(
            update(type(kind)).where(type(kind).id == kind.id).values(reporting_interval_seconds=60)
        )
    w.device = await make_device(w.zone, kind, "p-one", "Probe Alpha")
    other = await make_device(chiller, kind, "p-two", "Probe Beta")
    for device in (w.device, other):
        async with tenant_session(device.tenant_id) as db:
            await ingest_samples(
                db,
                device=device,
                samples=[
                    Sample(
                        ts=w.now - timedelta(minutes=m),
                        readings={"air.temperature": -18.25 + m, "door.open": m % 2 == 0},
                    )
                    for m in (50, 30, 10, 2)
                ],
                now=w.now,
            )
    async with system_session() as s:
        s.add(
            Alarm(
                tenant_id=tenant.id,
                device_id=other.id,
                rule_key="threshold:air.temperature",
                kind="threshold",
                severity="critical",
                raised_at=w.now - timedelta(minutes=5),
                last_evaluated_at=w.now,
                last_value=-4.5,
            )
        )
    _, w.key = await make_service_key(tenant, scopes=SCOPES, name=f"k{uuid.uuid4().hex[:6]}")
    return w


def _leaves(value: Any) -> Iterator[Any]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def _facts(text: str) -> tuple[set[str], set[float]]:
    wholes = set(_WHOLE.findall(text))
    return wholes, {float(n) for n in _NUMBER.findall(_WHOLE.sub(" ", text))}


def _text_facts_missing(text: str, data: dict[str, Any]) -> list[str]:
    leaves = list(_leaves(data))
    strings = [v for v in leaves if isinstance(v, str)]
    carried = {float(v) for v in leaves if isinstance(v, int | float) and not isinstance(v, bool)}
    # a digit inside a structured name or text counts as carried, like the name itself
    for s in strings:
        carried |= _facts(s)[1]
    wholes, numbers = _facts(text)
    missing = [w for w in wholes if not any(w in s for s in strings)]
    return missing + [str(n) for n in sorted(numbers - carried)]


def _cases(w: World) -> list[tuple[str, dict[str, Any]]]:
    since = (w.now - timedelta(hours=2)).isoformat()
    return [
        ("list_sites", {}),
        ("site_overview", {"siteId": str(w.site.id)}),
        ("list_zones", {"siteId": str(w.site.id)}),
        ("list_zones", {"siteId": str(w.site.id), "limit": 1}),
        ("find_devices", {}),
        ("find_devices", {"limit": 1}),
        ("find_devices", {"siteId": str(w.site.id), "liveness": "silent"}),
        ("get_device", {"deviceId": str(w.device.id)}),
        ("latest_readings", {"deviceIds": [str(w.device.id)]}),
        (
            "reading_history",
            {"deviceId": str(w.device.id), "keys": ["air.temperature"], "from": since},
        ),
        (
            "reading_history",
            {"deviceId": str(w.device.id), "keys": ["air.temperature", "door.open"], "from": since},
        ),
        ("list_alarms", {}),
        ("list_alarms", {"state": "cleared"}),
    ]


@pytest.mark.parametrize("index", range(13))
async def test_every_tool_text_facts_in_structured(door: ASGIApp, index: int) -> None:
    w = await _world()
    tool, arguments = _cases(w)[index]
    async with mcp_session(door, w.key) as session:
        result: CallToolResult = await session.call_tool(tool, arguments)
    assert result.isError is False, result.content
    assert result.structuredContent is not None
    text = text_of(result)
    assert _text_facts_missing(text, result.structuredContent) == [], text


def test_agreement_check_catches_an_unbacked_fact() -> None:
    data = {"total": 3, "id": "3f2504e0-4f89-41d3-9a0c-0305e82c3301", "at": "2026-11-22T01:02:03Z"}
    ok = "3 sites, 3f2504e0-4f89-41d3-9a0c-0305e82c3301 at 2026-11-22T01:02:03Z"
    assert _text_facts_missing(ok, data) == []
    assert _text_facts_missing("4 sites", data) == ["4.0"]
    assert _text_facts_missing("id 3f2504e0-4f89-41d3-9a0c-0305e82c3302", data)
