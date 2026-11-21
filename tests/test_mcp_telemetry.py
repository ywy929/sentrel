"""MCP telemetry tools: latest_readings and reading_history."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp.types import CallToolResult
from starlette.types import ASGIApp

from sentrel.db.session import tenant_session
from sentrel.devices.models import Device
from sentrel.telemetry.ingest import Sample, ingest_samples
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

CHANNELS: list[dict[str, object]] = [
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "door.open", "dataType": "boolean", "unit": None},
]


async def _setup(slug: str = "acme") -> tuple[Tenant, Device, str]:
    tenant = await make_tenant(slug)
    zone = await make_zone(await make_site(tenant))
    device = await make_device(zone, await make_device_type(tenant, channels=CHANNELS))
    _, key = await make_service_key(
        tenant,
        scopes=("mcp:use", "hierarchy:read", "telemetry:read"),
        name=f"k{uuid.uuid4().hex[:6]}",
    )
    return tenant, device, key


async def _ingest(device: Device, samples: list[tuple[datetime, dict[str, Any]]]) -> None:
    async with tenant_session(device.tenant_id) as db:
        await ingest_samples(
            db,
            device=device,
            samples=[Sample(ts=ts, readings=r) for ts, r in samples],
            now=datetime.now(UTC),
        )


async def _call(door: ASGIApp, key: str, tool: str, args: dict[str, Any]) -> CallToolResult:
    async with mcp_session(door, key) as session:
        return await session.call_tool(tool, args)


def _data(result: CallToolResult) -> dict[str, Any]:
    assert result.isError is False, result.content
    assert result.structuredContent is not None
    return result.structuredContent


def _iso(ts: datetime) -> str:
    return ts.isoformat()


async def test_latest_readings_age_seconds(door: ASGIApp) -> None:
    _, device, key = await _setup()
    seen = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=90)
    await _ingest(device, [(seen, {"air.temperature": 4.5, "door.open": True})])
    result = await _call(door, key, "latest_readings", {"deviceIds": [str(device.id)]})
    data = _data(result)
    now = datetime.fromisoformat(data["serverNow"])
    [item] = data["devices"]
    assert item["deviceId"] == str(device.id)
    by_key = {r["key"]: r for r in item["readings"]}
    temp = by_key["air.temperature"]
    assert temp["value"] == 4.5 and temp["unit"] == "°C"
    assert datetime.fromisoformat(temp["ts"]) == seen
    assert temp["ageSeconds"] == int((now - seen).total_seconds())
    assert 90 <= temp["ageSeconds"] < 120
    assert by_key["door.open"]["value"] is True
    text = text_of(result)
    assert "door.open = true" in text and "True" not in text
    assert str(device.id) in text and "air.temperature" in text and "4.5" in text
    assert data["notFound"] == []


async def test_latest_readings_not_found_listed(door: ASGIApp) -> None:
    _, device, key = await _setup("acme")
    _, other, _ = await _setup("globex")
    unknown = uuid.uuid4()
    result = await _call(
        door, key, "latest_readings", {"deviceIds": [str(device.id), str(other.id), str(unknown)]}
    )
    data = _data(result)
    assert [d["deviceId"] for d in data["devices"]] == [str(device.id)]
    assert data["notFound"] == [str(other.id), str(unknown)]
    text = text_of(result)
    assert str(other.id) in text and str(unknown) in text


async def test_latest_readings_rejects_empty_and_too_many(door: ASGIApp) -> None:
    _, _, key = await _setup()
    for ids in ([], [str(uuid.uuid4()) for _ in range(51)]):
        result = await _call(door, key, "latest_readings", {"deviceIds": ids})
        assert result.isError is True
        assert "deviceIds" in text_of(result)


async def test_history_window_validation_sentences(door: ASGIApp) -> None:
    _, device, key = await _setup()
    now = datetime.now(UTC).replace(microsecond=0)
    base = {"deviceId": str(device.id), "keys": ["air.temperature"]}

    async def fail(**window: Any) -> str:
        result = await _call(door, key, "reading_history", {**base, **window})
        assert result.isError is True
        return text_of(result)

    reversed_ = await fail(**{"from": _iso(now), "to": _iso(now - timedelta(hours=1))})
    assert "from" in reversed_ and "before" in reversed_
    too_long = await fail(**{"from": _iso(now - timedelta(days=40)), "to": _iso(now)})
    assert "31 days" in too_long
    naive = await fail(**{"from": "2026-01-01T00:00:00", "to": _iso(now)})
    assert "UTC offset" in naive and "from" in naive
    naive_to = await fail(**{"from": _iso(now - timedelta(hours=1)), "to": "2026-01-01T00:00:00"})
    assert "UTC offset" in naive_to and "to" in naive_to
    garbage = await fail(**{"from": "yesterday"})
    assert "ISO 8601" in garbage
    out_of_range = await fail(**{"from": "0001-01-01T00:00:00+14:00"})
    assert "out of range" in out_of_range
    long_key = await _call(
        door, key, "reading_history", {**base, "keys": ["k" * 5000], "from": _iso(now)}
    )
    assert long_key.isError is True and "keys" in text_of(long_key)
    unknown_key = await _call(
        door,
        key,
        "reading_history",
        {"deviceId": str(device.id), "keys": ["nope.key"], "from": _iso(now - timedelta(hours=1))},
    )
    assert unknown_key.isError is True
    assert "nope.key" in text_of(unknown_key) and "get_device" in text_of(unknown_key)


async def test_history_returns_samples_per_key(door: ASGIApp) -> None:
    _, device, key = await _setup()
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    await _ingest(
        device,
        [
            (start + timedelta(minutes=i), {"air.temperature": 1.0 + i, "door.open": i % 2 == 0})
            for i in range(3)
        ],
    )
    result = await _call(
        door,
        key,
        "reading_history",
        {
            "deviceId": str(device.id),
            "keys": ["air.temperature", "door.open"],
            "from": _iso(start - timedelta(minutes=1)),
        },
    )
    data = _data(result)
    series = {s["key"]: s for s in data["series"]}
    assert [p["value"] for p in series["air.temperature"]["samples"]] == [1.0, 2.0, 3.0]
    assert [p["value"] for p in series["door.open"]["samples"]] == [True, False, True]
    assert data["truncatedKeys"] == []
    assert "air.temperature" in text_of(result)
    assert datetime.fromisoformat(data["from"]) == start - timedelta(minutes=1)
    assert "from_" not in data
    assert datetime.fromisoformat(data["to"]) == datetime.fromisoformat(data["serverNow"])
    assert all(
        datetime.fromisoformat(p["ts"]) < datetime.fromisoformat(data["to"])
        for s in data["series"]
        for p in s["samples"]
    )


async def test_history_accepts_z_and_fractional_seconds(door: ASGIApp) -> None:
    _, device, key = await _setup()
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    await _ingest(device, [(start + timedelta(minutes=1), {"door.open": True})])
    begin = (start - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.250Z")
    finish = (start + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.5+00:00")
    result = await _call(
        door,
        key,
        "reading_history",
        {"deviceId": str(device.id), "keys": ["door.open"], "from": begin, "to": finish},
    )
    data = _data(result)
    assert [p["value"] for p in data["series"][0]["samples"]] == [True]
    assert datetime.fromisoformat(data["from"]) == datetime.fromisoformat(begin)
    assert datetime.fromisoformat(data["to"]) == datetime.fromisoformat(finish)


async def test_history_truncation_named(door: ASGIApp) -> None:
    _, device, key = await _setup()
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=12)
    await _ingest(
        device,
        [(start + timedelta(seconds=30 * i), {"air.temperature": float(i)}) for i in range(520)]
        + [(start + timedelta(seconds=30), {"door.open": True})],
    )
    result = await _call(
        door,
        key,
        "reading_history",
        {
            "deviceId": str(device.id),
            "keys": ["air.temperature", "door.open"],
            "from": _iso(start - timedelta(minutes=1)),
        },
    )
    data = _data(result)
    series = {s["key"]: s for s in data["series"]}
    assert len(series["air.temperature"]["samples"]) == 500
    assert series["air.temperature"]["samples"][0]["value"] == 0.0
    assert data["truncatedKeys"] == ["air.temperature"]
    text = text_of(result)
    assert "air.temperature" in text and "shorten" in text.lower() and "OLDEST 500" in text
    temp = series["air.temperature"]
    assert temp["count"] == 500 and temp["min"] == 0.0 and temp["max"] == 499.0
    assert "air.temperature: 500 samples" in text and "min 0.0, max 499.0" in text


async def test_history_cross_tenant_device_not_found(door: ASGIApp) -> None:
    _, _, key = await _setup("acme")
    _, other, _ = await _setup("globex")
    now = datetime.now(UTC)
    args = {"keys": ["air.temperature"], "from": _iso(now - timedelta(hours=1))}
    foreign = await _call(door, key, "reading_history", {"deviceId": str(other.id), **args})
    missing = await _call(door, key, "reading_history", {"deviceId": str(uuid.uuid4()), **args})
    assert foreign.isError is True and missing.isError is True
    assert text_of(foreign) == text_of(missing)
    assert "find_devices" in text_of(foreign)


async def test_telemetry_tools_need_telemetry_scope(door: ASGIApp) -> None:
    tenant, _, _ = await _setup()
    _, key = await make_service_key(tenant, scopes=("mcp:use", "hierarchy:read"), name="narrow")
    async with mcp_session(door, key) as session:
        names = {t.name for t in (await session.list_tools()).tools}
    assert "latest_readings" not in names and "reading_history" not in names
