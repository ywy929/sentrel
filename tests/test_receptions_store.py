"""The reception log: storage, isolation, monthly partitions and retention, on real Postgres."""

import hashlib
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sentrel.db.session import tenant_session
from sentrel.devices.models import Gateway
from sentrel.telemetry import partitions
from sentrel.telemetry.receptions import Reception, ReceptionRow, record_reception
from sentrel.tenancy.models import Tenant
from tests.factories import make_gateway, make_site, make_tenant

TODAY = date(2026, 11, 19)
PAYLOAD = b'{"t": 4.5}'


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _name(month: date, table: str = "receptions") -> str:
    return f"{table}_y{month:%Y}m{month:%m}"


async def _gateway(slug: str = "acme") -> tuple[Tenant, Gateway]:
    tenant = await make_tenant(slug)
    return tenant, await make_gateway(await make_site(tenant))


def _reception(gateway: Gateway, received_at: datetime, **overrides: object) -> Reception:
    values: dict[str, object] = {
        "gateway_id": gateway.id,
        "received_at": received_at,
        "message_id": "m-1",
        "device_id": None,
        "external_id": "dev-1",
        "payload_sha256": hashlib.sha256(PAYLOAD).digest(),
        "payload_size": len(PAYLOAD),
        "outcome": "stored",
    }
    values.update(overrides)
    return Reception(**values)  # type: ignore[arg-type]


async def _record(tenant: Tenant, reception: Reception) -> bool:
    async with tenant_session(tenant.id) as db:
        return await record_reception(db, tenant_id=tenant.id, reception=reception)


async def _exists(conn: AsyncConnection, name: str) -> bool:
    return (await conn.scalar(text("select to_regclass(:n)"), {"n": name})) is not None


async def test_record_and_read_back() -> None:
    tenant, gateway = await _gateway()
    received_at = _now()
    reception = _reception(
        gateway,
        received_at,
        rssi=-71,
        snr=7.25,
        accepted=3,
        duplicates=1,
        dropped_readings={"unknown_channel": 2},
    )
    assert await _record(tenant, reception) is True

    async with tenant_session(tenant.id) as db:
        row = (await db.scalars(select(ReceptionRow))).one()
    assert row.tenant_id == tenant.id
    assert (row.gateway_id, row.received_at, row.message_id) == (gateway.id, received_at, "m-1")
    assert row.device_id is None and row.external_id == "dev-1"
    assert row.payload_sha256 == hashlib.sha256(PAYLOAD).digest()
    assert row.payload_size == len(PAYLOAD)
    assert (row.rssi, row.snr) == (-71, 7.25)
    assert (row.outcome, row.reason, row.detail) == ("stored", None, None)
    assert (row.accepted, row.duplicates) == (3, 1)
    assert row.dropped_readings == {"unknown_channel": 2}


async def test_redelivery_returns_false_and_keeps_one_row(owner_conn: AsyncConnection) -> None:
    tenant, gateway = await _gateway()
    received_at = _now()
    assert await _record(tenant, _reception(gateway, received_at)) is True
    again = _reception(gateway, received_at, outcome="dropped", reason="duplicate_message")
    assert await _record(tenant, again) is False

    rows = (await owner_conn.execute(text("select outcome, reason from receptions"))).all()
    assert [tuple(r) for r in rows] == [("stored", None)]


async def test_other_tenant_cannot_see_reception() -> None:
    tenant, gateway = await _gateway("acme")
    other = await make_tenant("borealis")
    await _record(tenant, _reception(gateway, _now()))

    async with tenant_session(other.id) as db:
        assert (await db.scalar(text("select count(*) from receptions"))) == 0
    async with tenant_session(tenant.id) as db:
        assert (await db.scalar(text("select count(*) from receptions"))) == 1


async def test_new_month_partition_created_on_demand(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    tenant, gateway = await _gateway()
    month = date(2004, 4, 1)
    name = _name(month)
    try:
        assert not await _exists(owner_conn, name)
        received_at = datetime(2004, 4, 30, 23, 59, 59, tzinfo=UTC)
        assert await _record(tenant, _reception(gateway, received_at)) is True
        assert partitions.is_ensured(month, "receptions")
        stored = await owner_conn.scalar(text(f"select count(*) from {name}"))
        assert stored == 1

        row = (
            await owner_conn.execute(
                text(
                    "select c.relrowsecurity, c.relforcerowsecurity, "
                    "(select count(*) from pg_policy p where p.polrelid = c.oid), "
                    "has_table_privilege('sentrel_app', c.oid, 'SELECT'), "
                    "has_table_privilege('sentrel_app', c.oid, 'INSERT'), "
                    "has_table_privilege('sentrel_app', c.oid, 'UPDATE'), "
                    "has_table_privilege('sentrel_app', c.oid, 'DELETE') "
                    "from pg_class c where c.oid = to_regclass(:n)"
                ),
                {"n": name},
            )
        ).one()
        assert tuple(row) == (True, True, 1, False, False, False, False)
        policy = await owner_conn.scalar(
            text("select qual from pg_policies where tablename = :n"), {"n": name}
        )
        parent = await owner_conn.scalar(
            text("select qual from pg_policies where tablename = 'receptions'")
        )
        assert policy == parent
        async with app_engine.connect() as conn:
            with pytest.raises(DBAPIError, match="permission denied"):
                await conn.execute(text(f"select * from {name}"))
    finally:
        await owner_conn.execute(text(f"drop table if exists {name}"))


async def test_drop_expired_receptions_drops_only_whole_old_months(
    owner_conn: AsyncConnection,
) -> None:
    june, july, august = date(2026, 6, 1), date(2026, 7, 1), date(2026, 8, 1)
    telemetry_july = _name(july, "telemetry")
    telemetry_existed = await _exists(owner_conn, telemetry_july)
    try:
        await partitions.ensure_months({june, july, august}, "receptions")
        await partitions.ensure_months({july})
        assert all([await _exists(owner_conn, _name(m)) for m in (june, july, august)])

        dropped = await partitions.drop_expired_receptions(TODAY)

        # Cutoff 2026-08-21: July ends before it; August's last day is only 80 days ago.
        assert dropped == [_name(june), _name(july)]
        assert not await _exists(owner_conn, _name(june))
        assert not await _exists(owner_conn, _name(july))
        assert await _exists(owner_conn, _name(august))
        assert await _exists(owner_conn, telemetry_july)
        assert not partitions.is_ensured(july, "receptions")
        assert partitions.is_ensured(august, "receptions")
        assert partitions.is_ensured(july)
    finally:
        for month in (june, july, august):
            await owner_conn.execute(text(f"drop table if exists {_name(month)}"))
        if not telemetry_existed:
            await owner_conn.execute(text(f"drop table if exists {telemetry_july}"))


async def test_drop_expired_is_idempotent(owner_conn: AsyncConnection) -> None:
    july = date(2026, 7, 1)
    try:
        await partitions.ensure_months({july}, "receptions")
        assert await partitions.drop_expired_receptions(TODAY) == [_name(july)]
        assert await partitions.drop_expired_receptions(TODAY) == []
    finally:
        await owner_conn.execute(text(f"drop table if exists {_name(july)}"))


async def test_drop_function_never_touches_other_tables(owner_conn: AsyncConnection) -> None:
    month = date(2005, 5, 1)
    name = _name(month, "telemetry")
    try:
        await partitions.ensure_months({month})
        dropped = await partitions.drop_expired_receptions(TODAY)
        assert name not in dropped
        assert await _exists(owner_conn, name)
    finally:
        await owner_conn.execute(text(f"drop table if exists {name}"))


async def test_dropped_reason_check() -> None:
    tenant, gateway = await _gateway()
    with pytest.raises(IntegrityError, match="ck_receptions_reason_when_dropped"):
        await _record(tenant, _reception(gateway, _now(), outcome="dropped"))
    with pytest.raises(IntegrityError, match="ck_receptions_reason_when_dropped"):
        await _record(tenant, _reception(gateway, _now(), reason="unknown_device"))
    assert await _record(
        tenant, _reception(gateway, _now(), outcome="dropped", reason="unknown_device")
    )


async def test_receivedat_without_time_zone_is_refused() -> None:
    tenant, gateway = await _gateway()
    with pytest.raises(ValueError, match="time zone"):
        await _record(tenant, _reception(gateway, datetime(2026, 11, 19, 12, 0)))


async def test_ensure_months_keys_the_cache_by_table(owner_conn: AsyncConnection) -> None:
    month = date(2006, 6, 1)
    try:
        await partitions.ensure_months({month}, "receptions")
        assert partitions.is_ensured(month, "receptions")
        assert not partitions.is_ensured(month)
        assert not await _exists(owner_conn, _name(month, "telemetry"))
    finally:
        await owner_conn.execute(text(f"drop table if exists {_name(month)}"))


def test_retention_is_ninety_days() -> None:
    assert timedelta(days=90) == partitions.RECEPTION_RETENTION


async def test_drop_function_clamps_a_future_cutoff_to_the_retention_window(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    """The app role may call the function directly; no cutoff it passes can drop a month that
    is still inside the retention window, current month included."""
    server_today = await owner_conn.scalar(text("select (now() at time zone 'UTC')::date"))
    assert isinstance(server_today, date)
    current = server_today.replace(day=1)
    following = partitions.next_month(current)
    await partitions.ensure_months({current, following}, "receptions")
    kept_from = server_today - partitions.RECEPTION_RETENTION

    async with app_engine.begin() as conn:
        dropped = (
            await conn.scalars(
                text("select name from sentrel_drop_reception_partitions('9999-01-01') as name")
            )
        ).all()

    for name in dropped:
        month = date(int(name[12:16]), int(name[17:19]), 1)
        assert partitions.next_month(month) <= kept_from, f"{name} is inside retention"
    assert await _exists(owner_conn, _name(current))
    assert await _exists(owner_conn, _name(following))
