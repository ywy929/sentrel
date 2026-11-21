"""The shared event ingest service: ids, counters, skew, registered types, both strictness modes."""

import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.db.session import tenant_session
from sentrel.devices.models import Device
from sentrel.events.ingest import EventIn, StrictEventInvalid, event_id, ingest_events
from sentrel.events.registry import EventInvalid, validate_registered
from sentrel.tenancy.models import Tenant
from tests.factories import make_device, make_device_type, make_site, make_tenant, make_zone

NOW = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)


async def _device(slug: str = "acme") -> tuple[Tenant, Device, uuid.UUID]:
    tenant = await make_tenant(slug)
    site = await make_site(tenant)
    device = await make_device(await make_zone(site), await make_device_type(tenant))
    return tenant, device, site.id


async def _ingest(
    tenant: Tenant,
    device: Device,
    site_id: uuid.UUID,
    events: list[EventIn],
    *,
    strict: bool = False,
    source: Any = "broker",
) -> Any:
    async with tenant_session(tenant.id) as db:
        return await ingest_events(
            db, tenant.id, device.id, site_id, events, source=source, now=NOW, strict=strict
        )


async def _count(owner_conn: AsyncConnection) -> int:
    return (await owner_conn.execute(text("select count(*) from events"))).scalar_one()


def test_event_id_stable_and_zone_normalised() -> None:
    device_id = uuid.uuid4()
    plus8 = datetime(2026, 11, 21, 20, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    zulu = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)
    a = event_id(device_id, "door", plus8, {"a": 1, "b": {"x": "é", "y": 2}})
    b = event_id(device_id, "door", zulu, {"b": {"y": 2, "x": "é"}, "a": 1})
    assert a == b
    assert a != event_id(device_id, "door", zulu, {"a": 1, "b": 2})
    assert a != event_id(device_id, "other", zulu, {"a": 1, "b": {"x": "é", "y": 2}})
    assert a != event_id(uuid.uuid4(), "door", zulu, {"a": 1, "b": {"x": "é", "y": 2}})


async def test_same_instant_distinct_bodies_both_stored(owner_conn: AsyncConnection) -> None:
    tenant, device, site_id = await _device()
    events = [EventIn("door", NOW, {"n": 1}), EventIn("door", NOW, {"n": 2})]
    counts = await _ingest(tenant, device, site_id, events)
    assert (counts.inserted, counts.ignored, counts.dropped) == (2, 0, 0)
    assert await _count(owner_conn) == 2


async def test_redelivery_ignored_and_counters_sum_to_batch(owner_conn: AsyncConnection) -> None:
    tenant, device, site_id = await _device()
    first = EventIn("door", NOW, {"n": 1})
    other_zone = EventIn("door", NOW.astimezone(timezone(timedelta(hours=8))), {"n": 1})
    assert (await _ingest(tenant, device, site_id, [first])).inserted == 1
    batch = [first, other_zone, EventIn("door", NOW, {"n": 2}), EventIn("door", NOW, {"n": 2})]
    counts = await _ingest(tenant, device, site_id, batch, source="rest")
    assert (counts.inserted, counts.ignored, counts.dropped) == (1, 3, 0)
    assert await _count(owner_conn) == 2
    rows = (await owner_conn.execute(text("select source from events order by source"))).all()
    assert [r[0] for r in rows] == ["broker", "rest"]


async def test_future_skew_dropped_boundary(owner_conn: AsyncConnection) -> None:
    tenant, device, site_id = await _device()
    edge = EventIn("door", NOW + timedelta(hours=1), {})
    over = EventIn("door", NOW + timedelta(hours=1, seconds=1), {})
    counts = await _ingest(tenant, device, site_id, [edge, over], strict=True)
    assert (counts.inserted, counts.ignored, counts.dropped) == (1, 0, 1)
    assert await _count(owner_conn) == 1


async def test_site_id_and_received_at_stored(owner_conn: AsyncConnection) -> None:
    tenant, device, site_id = await _device()
    await _ingest(tenant, device, site_id, [EventIn("door", NOW, {"open": True})])
    row = (await owner_conn.execute(text("select site_id, received_at, body from events"))).one()
    assert row[0] == site_id
    assert row[1] == NOW
    assert row[2] == {"open": True}


def _snapshot(key: str) -> EventIn:
    return EventIn("snapshot", NOW, {"key": key, "contentType": "image/jpeg", "size": 5, "x": 1})


async def test_snapshot_other_tenant_or_device_key_rejects_whole_batch_rest(
    owner_conn: AsyncConnection,
) -> None:
    tenant, device, site_id = await _device()
    other_tenant, other_device, _ = await _device("borealis")
    own = f"t/{tenant.id}/d/{device.id}/2026/11/21/abc.jpg"
    bad_keys = [
        f"t/{other_tenant.id}/d/{other_device.id}/2026/11/21/abc.jpg",
        f"t/{tenant.id}/d/{other_device.id}/2026/11/21/abc.jpg",
        f"t/{tenant.id}/d/{device.id}/../{other_device.id}/x.jpg",
        f"t/{tenant.id}/d/{device.id}//x.jpg",
        f"t/{tenant.id}/d/{device.id}",
        "",
    ]
    for key in bad_keys:
        with pytest.raises(StrictEventInvalid) as caught:
            await _ingest(
                tenant,
                device,
                site_id,
                [EventIn("door", NOW, {}), _snapshot(own), _snapshot(key)],
                strict=True,
                source="rest",
            )
        assert (caught.value.index, caught.value.field) == (2, "body.key"), key
    assert await _count(owner_conn) == 0
    ok = await _ingest(tenant, device, site_id, [_snapshot(own)], strict=True)
    assert ok.inserted == 1


async def test_snapshot_missing_key_rejects_rest_drops_nonstrict(
    owner_conn: AsyncConnection,
) -> None:
    tenant, device, site_id = await _device()
    events = [EventIn("snapshot", NOW, {"size": 3}), EventIn("door", NOW, {})]
    with pytest.raises(StrictEventInvalid) as caught:
        await _ingest(tenant, device, site_id, events, strict=True)
    assert (caught.value.index, caught.value.field) == (0, "body.key")
    assert await _count(owner_conn) == 0
    counts = await _ingest(tenant, device, site_id, events, strict=False)
    assert (counts.inserted, counts.ignored, counts.dropped) == (1, 0, 1)
    assert await _count(owner_conn) == 1


async def test_unregistered_type_any_object_body_stored(owner_conn: AsyncConnection) -> None:
    tenant, device, site_id = await _device()
    body = {"key": 5, "nested": {"list": [1, "two", None, {"k": 1.5}]}, "é": "ü"}
    counts = await _ingest(tenant, device, site_id, [EventIn("custom.thing-1", NOW, body)])
    assert counts.inserted == 1
    stored = (await owner_conn.execute(text("select body from events"))).scalar_one()
    assert stored == body


async def test_unstorable_or_oversized_body_and_bad_type(owner_conn: AsyncConnection) -> None:
    tenant, device, site_id = await _device()
    bad = [
        EventIn("door", NOW, {"a": "x\x00y"}),
        EventIn("door", NOW, {"a": "x" * 17000}),
        EventIn("door", NOW, {"a": float("nan")}),
        EventIn("door", NOW, {"a": "\ud800"}),
        EventIn("Bad Type", NOW, {}),
        EventIn("door", datetime(2026, 11, 21, 12, 0, 0), {}),
    ]
    counts = await _ingest(tenant, device, site_id, [*bad, EventIn("door", NOW, {"ok": "\\u0000"})])
    assert (counts.inserted, counts.ignored, counts.dropped) == (1, 0, 6)
    with pytest.raises(StrictEventInvalid):
        await _ingest(tenant, device, site_id, bad, strict=True)
    assert await _count(owner_conn) == 1


def test_validate_registered_snapshot_shapes() -> None:
    tenant_id, device_id = uuid.uuid4(), uuid.uuid4()
    key = f"t/{tenant_id}/d/{device_id}/a.jpg"
    validate_registered("snapshot", {"key": key}, tenant_id=tenant_id, device_id=device_id)
    validate_registered("unknown", {"key": 1}, tenant_id=tenant_id, device_id=device_id)
    for body, field in [
        ({"key": key, "size": -1}, "size"),
        ({"key": key, "size": "5"}, "size"),
        ({"key": key, "contentType": 3}, "contentType"),
        ({"key": 7}, "key"),
    ]:
        with pytest.raises(EventInvalid) as caught:
            validate_registered("snapshot", body, tenant_id=tenant_id, device_id=device_id)
        assert caught.value.field == field


def test_event_id_golden_vector() -> None:
    """Pins the derivation: a change here would re-key every stored event."""
    ts = datetime(2026, 11, 21, 12, 0, 0, 123456, tzinfo=UTC)
    got = event_id(
        uuid.UUID("11111111-2222-3333-4444-555555555555"), "door", ts, {"b": 1, "a": "é"}
    )
    assert str(got) == "502dacb2-f25c-50c8-b45a-10892781355a"


async def test_out_of_range_ts_rejected_strict_dropped_nonstrict(
    owner_conn: AsyncConnection,
) -> None:
    tenant, device, site_id = await _device()
    extreme = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))
    events = [EventIn("door", extreme, {}), EventIn("door", NOW, {})]
    with pytest.raises(StrictEventInvalid) as caught:
        await _ingest(tenant, device, site_id, events, strict=True)
    assert (caught.value.index, caught.value.field) == (0, "ts")
    counts = await _ingest(tenant, device, site_id, events)
    assert (counts.inserted, counts.ignored, counts.dropped) == (1, 0, 1)
