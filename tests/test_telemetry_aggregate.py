"""Aggregated history: one channel per device per bucket, for a whole site."""

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from sentrel.db.session import tenant_session
from sentrel.devices.models import Device
from sentrel.hierarchy.models import Site, Zone
from sentrel.telemetry.ingest import Sample, ingest_samples
from sentrel.tenancy.models import Tenant
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

CHANNELS: list[dict[str, object]] = [
    {"key": "power", "dataType": "number", "unit": "W"},
    {"key": "energy.total", "dataType": "number", "unit": "kWh"},
    {"key": "door.open", "dataType": "boolean"},
]


async def _setup(slug: str = "acme") -> tuple[Tenant, Site, Zone, list[Device], dict[str, str]]:
    tenant = await make_tenant(slug)
    site = await make_site(tenant, timezone="Europe/London")
    zone = await make_zone(site)
    device_type = await make_device_type(tenant, channels=CHANNELS)
    devices = [
        await make_device(zone, device_type, external_id="m1", name="Meter 1"),
        await make_device(zone, device_type, external_id="m2", name="Meter 2"),
    ]
    viewer = await make_user(f"viewer@{slug}.example", tenant=tenant, role="viewer")
    return tenant, site, zone, devices, auth_headers(viewer, tenant)


async def _ingest(device: Device, samples: list[tuple[datetime, dict[str, Any]]]) -> None:
    async with tenant_session(device.tenant_id) as db:
        result = await ingest_samples(
            db,
            device=device,
            samples=[Sample(ts=ts, readings=r) for ts, r in samples],
            now=datetime.now(UTC),
        )
    assert not result.dropped, result.dropped


def _url(site: Site, **params: Any) -> str:
    q = "&".join(
        f"{k}={quote(v.isoformat() if isinstance(v, datetime) else str(v), safe='')}"
        for k, v in params.items()
    )
    return f"/api/v1/sites/{site.id}/telemetry/aggregate?{q}"


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    """A time in November 2026 (London is on UTC then)."""
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


async def test_average_per_hour(client: httpx.AsyncClient) -> None:
    _, site, _, (m1, m2), h = await _setup()
    await _ingest(
        m1,
        [
            (_at(2, 10, 10), {"power": 2.0}),
            (_at(2, 10, 40), {"power": 4.0}),
            (_at(2, 11, 5), {"power": 9.0}),
        ],
    )
    await _ingest(m2, [(_at(2, 10, 20), {"power": 1.0})])
    r = await client.get(
        _url(
            site, channel="power", bucket="hour", fn="avg", **{"from": _at(2, 10), "to": _at(2, 12)}
        ),
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["bucket"], body["fn"], body["timezone"]) == ("hour", "avg", "Europe/London")
    series = {s["deviceId"]: s["points"] for s in body["series"]}
    assert series[str(m1.id)] == [
        {"start": "2026-11-02T10:00:00Z", "value": 3.0, "count": 2},
        {"start": "2026-11-02T11:00:00Z", "value": 9.0, "count": 1},
    ]
    assert series[str(m2.id)] == [{"start": "2026-11-02T10:00:00Z", "value": 1.0, "count": 1}]


async def test_sum_per_day(client: httpx.AsyncClient) -> None:
    _, site, _, (m1, _), h = await _setup()
    await _ingest(
        m1,
        [
            (_at(3, 1), {"power": 1.5}),
            (_at(3, 23), {"power": 2.5}),
            (_at(4, 0, 30), {"power": 7.0}),
        ],
    )
    r = await client.get(
        _url(site, channel="power", bucket="day", fn="sum", **{"from": _at(3, 0), "to": _at(5, 0)}),
        headers=h,
    )
    points = {s["deviceId"]: s["points"] for s in r.json()["series"]}[str(m1.id)]
    assert [(p["start"], p["value"]) for p in points] == [
        ("2026-11-03T00:00:00Z", 4.0),
        ("2026-11-04T00:00:00Z", 7.0),
    ]


async def test_growth_counts_the_step_into_each_bucket_and_a_reset_from_zero(
    client: httpx.AsyncClient,
) -> None:
    _, site, _, (m1, _), h = await _setup()
    await _ingest(
        m1,
        [
            (_at(5, 9, 55), {"energy.total": 98.0}),  # before the range: the step into 10:00 counts
            (_at(5, 10, 10), {"energy.total": 100.0}),
            (_at(5, 10, 50), {"energy.total": 110.0}),
            (_at(5, 11, 10), {"energy.total": 2.0}),  # the meter reset: counted from zero
            (_at(5, 11, 40), {"energy.total": 7.0}),
        ],
    )
    r = await client.get(
        _url(
            site,
            channel="energy.total",
            bucket="hour",
            fn="growth",
            **{"from": _at(5, 10), "to": _at(5, 12)},
        ),
        headers=h,
    )
    points = {s["deviceId"]: s["points"] for s in r.json()["series"]}[str(m1.id)]
    assert [(p["start"], p["value"]) for p in points] == [
        ("2026-11-05T10:00:00Z", 12.0),  # 98 -> 100 -> 110
        ("2026-11-05T11:00:00Z", 7.0),  # 110 -> 2 (reset: +2) -> 7 (+5)
    ]
    assert all(p["value"] >= 0 for p in points)


async def test_local_days_across_the_clock_change_are_single_buckets(
    client: httpx.AsyncClient,
) -> None:
    # London leaves summer time at 02:00 local on 25 October 2026: that day has 25 hours.
    _, site, _, (m1, _), h = await _setup()
    start = datetime(2026, 10, 24, 23, 0, tzinfo=UTC)  # midnight on the 25th, local summer time
    await _ingest(
        m1, [(start + timedelta(hours=i, minutes=30), {"power": 1.0}) for i in range(25 + 24)]
    )
    r = await client.get(
        _url(
            site,
            channel="power",
            bucket="day",
            fn="sum",
            **{"from": start, "to": datetime(2026, 10, 27, 0, 0, tzinfo=UTC)},
        ),
        headers=h,
    )
    points = {s["deviceId"]: s["points"] for s in r.json()["series"]}[str(m1.id)]
    assert [(p["start"], p["count"]) for p in points] == [
        ("2026-10-24T23:00:00Z", 25),  # 25 October, local midnight in summer time
        ("2026-10-26T00:00:00Z", 24),  # 26 October, local midnight in winter time
    ]


async def test_local_hours_on_the_night_the_clocks_go_back_stay_distinct(
    client: httpx.AsyncClient,
) -> None:
    # 01:00-02:00 local happens twice on 25 October 2026: once in summer time (00:00Z), once in
    # winter time (01:00Z). They are two hours, never merged into one bucket.
    _, site, _, (m1, _), h = await _setup()
    await _ingest(
        m1,
        [
            (datetime(2026, 10, 25, 0, 30, tzinfo=UTC), {"power": 1.0}),
            (datetime(2026, 10, 25, 1, 30, tzinfo=UTC), {"power": 3.0}),
        ],
    )
    r = await client.get(
        _url(
            site,
            channel="power",
            bucket="hour",
            fn="avg",
            **{
                "from": datetime(2026, 10, 24, 23, 0, tzinfo=UTC),
                "to": datetime(2026, 10, 25, 3, 0, tzinfo=UTC),
            },
        ),
        headers=h,
    )
    points = {s["deviceId"]: s["points"] for s in r.json()["series"]}[str(m1.id)]
    assert [(p["start"], p["value"]) for p in points] == [
        ("2026-10-25T00:00:00Z", 1.0),
        ("2026-10-25T01:00:00Z", 3.0),
    ]


async def test_empty_buckets_are_left_out(client: httpx.AsyncClient) -> None:
    _, site, _, (m1, _), h = await _setup()
    await _ingest(m1, [(_at(6, 8), {"power": 1.0}), (_at(6, 14), {"power": 2.0})])
    r = await client.get(
        _url(
            site, channel="power", bucket="hour", fn="avg", **{"from": _at(6, 0), "to": _at(7, 0)}
        ),
        headers=h,
    )
    points = {s["deviceId"]: s["points"] for s in r.json()["series"]}[str(m1.id)]
    assert [p["start"] for p in points] == ["2026-11-06T08:00:00Z", "2026-11-06T14:00:00Z"]


async def test_filters_by_zone_or_device(client: httpx.AsyncClient) -> None:
    tenant, site, _, (m1, m2), h = await _setup()
    other_zone = await make_zone(site, "Freezer 2")
    other = await make_device(
        other_zone,
        await make_device_type(tenant, name="Other", channels=CHANNELS),
        external_id="o1",
        name="Other",
    )
    for d in (m1, m2, other):
        await _ingest(d, [(_at(8, 10), {"power": 1.0})])
    window = {"from": _at(8, 0), "to": _at(9, 0)}
    zone = await client.get(
        _url(site, channel="power", bucket="day", fn="sum", zoneId=other_zone.id, **window),
        headers=h,
    )
    assert [s["deviceId"] for s in zone.json()["series"]] == [str(other.id)]
    one = await client.get(
        _url(site, channel="power", bucket="day", fn="sum", deviceId=m2.id, **window), headers=h
    )
    assert [s["deviceId"] for s in one.json()["series"]] == [str(m2.id)]


async def test_the_limits(client: httpx.AsyncClient) -> None:
    _, site, _, _, h = await _setup()
    base = {"channel": "power", "fn": "avg"}
    too_long = await client.get(
        _url(
            site, bucket="day", **base, **{"from": _at(1, 0) - timedelta(days=93), "to": _at(1, 0)}
        ),
        headers=h,
    )
    assert too_long.status_code == 422
    too_many = await client.get(
        _url(
            site, bucket="hour", **base, **{"from": _at(1, 0) - timedelta(days=42), "to": _at(1, 0)}
        ),
        headers=h,
    )
    assert too_many.status_code == 422
    backwards = await client.get(
        _url(site, bucket="hour", **base, **{"from": _at(2, 0), "to": _at(1, 0)}), headers=h
    )
    assert backwards.status_code == 422
    unknown = await client.get(
        _url(site, bucket="hour", fn="avg", channel="nope", **{"from": _at(1, 0), "to": _at(2, 0)}),
        headers=h,
    )
    assert unknown.status_code == 200
    assert unknown.json()["series"] == []
    boolean = await client.get(
        _url(
            site,
            bucket="hour",
            fn="sum",
            channel="door.open",
            **{"from": _at(1, 0), "to": _at(2, 0)},
        ),
        headers=h,
    )
    assert boolean.status_code == 200
    assert boolean.json()["series"] == []


async def test_another_tenants_site_is_404(
    client: httpx.AsyncClient, client_b: httpx.AsyncClient
) -> None:
    _, site, _, (m1, _), _h = await _setup()
    await _ingest(m1, [(_at(2, 10), {"power": 1.0})])
    r = await client_b.get(
        _url(site, channel="power", bucket="hour", fn="avg", **{"from": _at(2, 0), "to": _at(3, 0)})
    )
    assert r.status_code == 404
