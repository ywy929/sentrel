"""The telemetry store and the shared ingest service, against real Postgres."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from sentrel.db import engine as db_engine
from sentrel.db.session import tenant_session
from sentrel.devices.models import Device
from sentrel.errors import AppError
from sentrel.main import create_app
from sentrel.telemetry import partitions
from sentrel.telemetry.ingest import Dropped, IngestResult, Sample, ingest_samples
from sentrel.tenancy.models import Tenant
from tests.factories import make_device, make_device_type, make_site, make_tenant, make_zone

CHANNELS: list[dict[str, object]] = [
    {"key": "air.temperature", "dataType": "number", "unit": "°C"},
    {"key": "door.open", "dataType": "boolean", "unit": None},
    {"key": "count", "dataType": "integer", "unit": None},
    {"key": "label", "dataType": "string", "unit": None},
]
TIMEOUT = 10  # seconds; a safety net only


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _month(ts: datetime) -> date:
    return ts.astimezone(UTC).date().replace(day=1)


def _partition_name(month: date) -> str:
    return f"telemetry_y{month:%Y}m{month:%m}"


async def _device(slug: str = "acme") -> tuple[Tenant, Device]:
    tenant = await make_tenant(slug)
    zone = await make_zone(await make_site(tenant))
    device_type = await make_device_type(tenant, channels=CHANNELS)
    return tenant, await make_device(zone, device_type)


async def _ingest(device: Device, samples: list[Sample], now: datetime) -> IngestResult:
    async with tenant_session(device.tenant_id) as db:
        return await ingest_samples(db, device=device, samples=samples, now=now)


async def _history(conn: AsyncConnection, device: Device) -> list[tuple[Any, ...]]:
    result = await conn.execute(
        text(
            "select channel_key, ts, val_num, val_bool, val_str, tenant_id from telemetry "
            "where device_id = :d order by channel_key, ts"
        ),
        {"d": device.id},
    )
    return [tuple(r) for r in result]


async def _latest(conn: AsyncConnection, device: Device) -> dict[str, tuple[Any, ...]]:
    result = await conn.execute(
        text(
            "select channel_key, ts, val_num, val_bool, val_str, tenant_id from telemetry_latest "
            "where device_id = :d"
        ),
        {"d": device.id},
    )
    return {r[0]: tuple(r[1:]) for r in result}


async def test_writes_history_and_latest(owner_conn: AsyncConnection) -> None:
    tenant, device = await _device()
    now = _now()
    t1, t2 = now - timedelta(minutes=2), now - timedelta(minutes=1)
    result = await _ingest(
        device,
        [
            Sample(t1, {"air.temperature": 4.5, "door.open": "false", "count": "3"}),
            Sample(t2, {"air.temperature": "5", "label": "defrost"}),
        ],
        now,
    )
    assert result == IngestResult(accepted=5, duplicates=0, dropped=[])

    history = await _history(owner_conn, device)
    assert history == [
        ("air.temperature", t1, 4.5, None, None, tenant.id),
        ("air.temperature", t2, 5.0, None, None, tenant.id),
        ("count", t1, 3.0, None, None, tenant.id),
        ("door.open", t1, None, False, None, tenant.id),
        ("label", t2, None, None, "defrost", tenant.id),
    ]
    latest = await _latest(owner_conn, device)
    assert latest == {
        "air.temperature": (t2, 5.0, None, None, tenant.id),
        "count": (t1, 3.0, None, None, tenant.id),
        "door.open": (t1, None, False, None, tenant.id),
        "label": (t2, None, None, "defrost", tenant.id),
    }


async def test_resend_is_all_duplicates_and_changes_nothing(owner_conn: AsyncConnection) -> None:
    _, device = await _device()
    now = _now()
    samples = [
        Sample(now - timedelta(minutes=2), {"air.temperature": 4.5, "door.open": True}),
        Sample(now - timedelta(minutes=1), {"air.temperature": 4.7}),
    ]
    first = await _ingest(device, samples, now)
    assert first == IngestResult(accepted=3, duplicates=0, dropped=[])
    history = await _history(owner_conn, device)
    latest_rows = await owner_conn.execute(
        text("select channel_key, updated_at from telemetry_latest where device_id = :d"),
        {"d": device.id},
    )
    latest_before = sorted(tuple(r) for r in latest_rows)

    again = await _ingest(device, samples, now + timedelta(seconds=5))
    assert again == IngestResult(accepted=0, duplicates=3, dropped=[])
    assert await _history(owner_conn, device) == history
    latest_rows = await owner_conn.execute(
        text("select channel_key, updated_at from telemetry_latest where device_id = :d"),
        {"d": device.id},
    )
    assert sorted(tuple(r) for r in latest_rows) == latest_before


async def test_older_sample_lands_in_history_but_not_latest(owner_conn: AsyncConnection) -> None:
    _, device = await _device()
    now = _now()
    newer, older = now - timedelta(minutes=1), now - timedelta(minutes=10)
    await _ingest(device, [Sample(newer, {"air.temperature": 6.0})], now)
    result = await _ingest(device, [Sample(older, {"air.temperature": 2.0})], now)
    assert result == IngestResult(accepted=1, duplicates=0, dropped=[])

    history = await _history(owner_conn, device)
    assert [(r[1], r[2]) for r in history] == [(older, 2.0), (newer, 6.0)]
    latest = await _latest(owner_conn, device)
    assert latest["air.temperature"][:2] == (newer, 6.0)


async def test_same_key_and_ts_twice_in_one_request_keeps_first(
    owner_conn: AsyncConnection,
) -> None:
    _, device = await _device()
    now = _now()
    ts = now - timedelta(minutes=1)
    result = await _ingest(
        device,
        [
            Sample(ts, {"air.temperature": 1.0}),
            Sample(ts, {"air.temperature": 2.0, "door.open": True}),
            # The same instant written in another time zone is the same timestamp.
            Sample(ts.astimezone(datetime.now().astimezone().tzinfo), {"air.temperature": 3.0}),
        ],
        now,
    )
    assert result == IngestResult(accepted=2, duplicates=2, dropped=[])
    history = await _history(owner_conn, device)
    assert [(r[0], r[2], r[3]) for r in history] == [
        ("air.temperature", 1.0, None),
        ("door.open", None, True),
    ]
    assert (await _latest(owner_conn, device))["air.temperature"][1] == 1.0


async def test_unknown_channel_and_invalid_value_are_dropped_with_reasons(
    owner_conn: AsyncConnection,
) -> None:
    _, device = await _device()
    now = _now()
    ts = now - timedelta(minutes=1)
    hostile: dict[str, object] = {
        "air.temperature": True,
        "door.open": "yes",
        "count": 2**53 + 1,
        "label": "x" * 10_000,
        "air.pressure": 1013,
    }
    result = await _ingest(
        device,
        [
            Sample(ts, hostile),
            Sample(ts + timedelta(seconds=1), {"air.temperature": {"v": 1}, "count": None}),
            Sample(ts + timedelta(seconds=2), {"air.temperature": "12.5", "count": 7.0}),
            Sample(ts + timedelta(seconds=3), {"label": "nul\x00inside"}),
            Sample(ts + timedelta(seconds=4), {"label": "lone \ud800 surrogate"}),
        ],
        now,
    )
    assert result.accepted == 2 and result.duplicates == 0
    assert sorted(result.dropped, key=lambda d: (d.ts, d.key or "")) == [
        Dropped(ts, "air.pressure", "unknown_channel"),
        Dropped(ts, "air.temperature", "invalid_value"),
        Dropped(ts, "count", "invalid_value"),
        Dropped(ts, "door.open", "invalid_value"),
        Dropped(ts, "label", "invalid_value"),
        Dropped(ts + timedelta(seconds=1), "air.temperature", "invalid_value"),
        Dropped(ts + timedelta(seconds=1), "count", "invalid_value"),
        Dropped(ts + timedelta(seconds=3), "label", "invalid_value"),
        Dropped(ts + timedelta(seconds=4), "label", "invalid_value"),
    ]
    history = await _history(owner_conn, device)
    assert [(r[0], r[2]) for r in history] == [("air.temperature", 12.5), ("count", 7.0)]


async def test_future_and_stale_samples_are_dropped_whole(owner_conn: AsyncConnection) -> None:
    _, device = await _device()
    now = _now()
    future = now + timedelta(minutes=61)
    stale = now - timedelta(days=91)
    edge_future = now + timedelta(hours=1)
    edge_stale = now - timedelta(days=90)
    result = await _ingest(
        device,
        [
            Sample(future, {"air.temperature": 1.0, "door.open": True}),
            Sample(stale, {"air.temperature": 1.0}),
            Sample(edge_future, {"air.temperature": 2.0}),
            Sample(edge_stale, {"air.temperature": 3.0}),
        ],
        now,
    )
    assert result.accepted == 2 and result.duplicates == 0
    assert result.dropped == [
        Dropped(future, None, "future_timestamp"),
        Dropped(stale, None, "stale_timestamp"),
    ]
    history = await _history(owner_conn, device)
    assert [r[1] for r in history] == [edge_stale, edge_future]


async def test_sample_in_month_without_partition_is_stored(owner_conn: AsyncConnection) -> None:
    _, device = await _device()
    now = _now()
    ts = now - timedelta(days=60)
    name = _partition_name(_month(ts))
    await owner_conn.execute(text(f"drop table if exists {name}"))
    partitions.reset_cache()
    assert (await owner_conn.scalar(text("select to_regclass(:n)"), {"n": name})) is None

    result = await _ingest(device, [Sample(ts, {"air.temperature": 1.5})], now)
    assert result == IngestResult(accepted=1, duplicates=0, dropped=[])
    assert (await owner_conn.scalar(text("select to_regclass(:n)::text"), {"n": name})) == name
    stored = await owner_conn.scalar(
        text(f"select count(*) from {name} where device_id = :d"), {"d": device.id}
    )
    assert stored == 1


async def test_partition_has_forced_rls_and_app_role_cannot_read_it_directly(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    name = _partition_name(_month(_now()))
    row = (
        await owner_conn.execute(
            text(
                "select c.relrowsecurity, c.relforcerowsecurity, "
                "(select count(*) from pg_policy p where p.polrelid = c.oid), "
                "has_table_privilege('sentrel_app', c.oid, 'SELECT'), "
                "has_table_privilege('sentrel_app', c.oid, 'INSERT') "
                "from pg_class c where c.oid = to_regclass(:n)"
            ),
            {"n": name},
        )
    ).one()
    assert tuple(row) == (True, True, 1, False, False)
    policy = await owner_conn.scalar(
        text("select qual from pg_policies where tablename = :n"), {"n": name}
    )
    parent = await owner_conn.scalar(
        text("select qual from pg_policies where tablename = 'telemetry'")
    )
    assert policy == parent

    async with app_engine.connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied"):
            await conn.execute(text(f"select * from {name}"))


async def test_ensure_partition_concurrently_from_two_sessions_creates_one(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    month = date(2001, 1, 1)
    name = _partition_name(month)
    ensure = text("select sentrel_ensure_telemetry_partition(:m)")
    try:
        async with app_engine.connect() as first, app_engine.connect() as second:
            await first.begin()
            await first.execute(ensure, {"m": month})  # holds the lock, creation uncommitted

            async def other() -> None:
                await second.begin()
                await second.execute(ensure, {"m": month})
                await second.commit()

            task = asyncio.create_task(other())
            await asyncio.sleep(0.3)
            assert not task.done(), "second caller should wait on the advisory lock"
            await first.commit()
            await asyncio.wait_for(task, TIMEOUT)

        count = await owner_conn.scalar(
            text(
                "select count(*) from pg_inherits i join pg_class c on c.oid = i.inhrelid "
                "where i.inhparent = 'telemetry'::regclass and c.relname = :n"
            ),
            {"n": name},
        )
        assert count == 1
    finally:
        await owner_conn.execute(text(f"drop table if exists {name}"))


async def test_ensure_months_gives_up_with_503_when_telemetry_is_locked(
    owner_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    month = date(2002, 2, 1)
    name = _partition_name(month)
    monkeypatch.setattr(partitions, "LOCK_TIMEOUT_MS", 300)
    try:
        async with owner_engine.connect() as holder:
            await holder.execute(text(f"drop table if exists {name}"))
            # Any lock on the parent, even the weakest, blocks CREATE TABLE ... PARTITION OF.
            await holder.execute(text("begin"))
            await holder.execute(text("lock table telemetry in access share mode"))
            try:
                with pytest.raises(AppError) as caught:
                    await asyncio.wait_for(partitions.ensure_months({month}), TIMEOUT)
            finally:
                await holder.execute(text("rollback"))
        assert caught.value.status == 503
        assert caught.value.code == "telemetry_busy"
        assert not partitions.is_ensured(month)

        # Once the lock is gone the same call succeeds and is remembered.
        await asyncio.wait_for(partitions.ensure_months({month}), TIMEOUT)
        assert partitions.is_ensured(month)
    finally:
        async with owner_engine.connect() as conn:
            await conn.execute(text(f"drop table if exists {name}"))


async def test_tenant_id_comes_from_the_device_and_rls_hides_it_from_other_tenant(
    owner_conn: AsyncConnection,
) -> None:
    tenant, device = await _device("acme")
    other = await make_tenant("borealis")
    now = _now()
    await _ingest(device, [Sample(now, {"air.temperature": 1.0})], now)

    assert {r[5] for r in await _history(owner_conn, device)} == {tenant.id}
    assert {r[4] for r in (await _latest(owner_conn, device)).values()} == {tenant.id}
    async with tenant_session(other.id) as db:
        assert (await db.scalar(text("select count(*) from telemetry"))) == 0
        assert (await db.scalar(text("select count(*) from telemetry_latest"))) == 0
    async with tenant_session(tenant.id) as db:
        assert (await db.scalar(text("select count(*) from telemetry"))) == 1
        assert (await db.scalar(text("select count(*) from telemetry_latest"))) == 1


async def test_thousand_readings_write_in_one_call(owner_conn: AsyncConnection) -> None:
    _, device = await _device()
    now = _now()
    samples = [
        Sample(
            now - timedelta(seconds=i),
            {"air.temperature": i / 10, "door.open": i % 2, "count": i, "label": f"s{i}"},
        )
        for i in range(250)
    ]
    result = await _ingest(device, samples, now)
    assert result == IngestResult(accepted=1000, duplicates=0, dropped=[])
    count = await owner_conn.scalar(
        text("select count(*) from telemetry where device_id = :d"), {"d": device.id}
    )
    assert count == 1000
    latest = await _latest(owner_conn, device)
    assert {k: v[0] for k, v in latest.items()} == {k: now for k in latest}
    assert len(latest) == 4


def test_migration_downgrade_drops_partitions_and_function(
    alembic_cfg_fresh_db: tuple[Config, str],
) -> None:
    cfg, url = alembic_cfg_fresh_db

    async def state() -> tuple[list[str], int]:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                tables = (
                    await conn.scalars(
                        text(
                            "select relname::text from pg_class "
                            "where relname like 'telemetry%' and relkind in ('r', 'p') "
                            "order by 1"
                        )
                    )
                ).all()
                functions = await conn.scalar(
                    text(
                        "select count(*) from pg_proc "
                        "where proname = 'sentrel_ensure_telemetry_partition'"
                    )
                )
                return list(tables), int(functions or 0)
        finally:
            await engine.dispose()

    command.upgrade(cfg, "head")
    this_month = _month(_now())
    next_month = (this_month + timedelta(days=32)).replace(day=1)
    tables, functions = asyncio.run(state())
    assert tables == sorted(
        ["telemetry", "telemetry_latest", _partition_name(this_month), _partition_name(next_month)]
    )
    assert functions == 1

    command.downgrade(cfg, "0008")
    assert asyncio.run(state()) == ([], 0)


async def test_ensure_months_does_not_take_a_connection_from_the_request_pool(
    test_settings: Any, app_engine: AsyncEngine, owner_engine: AsyncEngine
) -> None:
    """Ingest calls ensure_months while its request already holds a pooled connection. If the
    DDL also came from that pool, enough concurrent cold ingests would each hold one and wait
    for another until the pool timed out. With the request pool exhausted it must still work."""
    month = date(2003, 3, 1)
    name = _partition_name(month)
    tiny = create_async_engine(
        test_settings.database_url, pool_size=1, max_overflow=0, pool_timeout=1
    )
    db_engine.configure(test_settings.database_url, tiny)
    try:
        async with tiny.connect():  # the pool's only connection, as a request would hold it
            await asyncio.wait_for(partitions.ensure_months({month}), TIMEOUT)
        assert partitions.is_ensured(month)
        assert isinstance(db_engine.get_ddl_engine().pool, NullPool)
    finally:
        db_engine.configure(test_settings.database_url, app_engine)
        await tiny.dispose()
        async with owner_engine.connect() as conn:
            await conn.execute(text(f"drop table if exists {name}"))


async def test_app_startup_ensures_current_and_next_month(test_settings: Any) -> None:
    now = datetime.now(UTC)
    current = _month(now)
    following = (current + timedelta(days=32)).replace(day=1)
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        assert partitions.is_ensured(current)
        assert partitions.is_ensured(following)
        assert partitions.is_ensured(current, "receptions")
        assert partitions.is_ensured(following, "receptions")


async def test_app_startup_survives_a_failed_warm_up(
    test_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(_: set[date], table: str = "telemetry") -> None:
        raise OSError("database not ready")

    monkeypatch.setattr(partitions, "ensure_months", fail)
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        assert not partitions.is_ensured(_month(datetime.now(UTC)))
