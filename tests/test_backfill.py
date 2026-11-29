"""Backfilling Eastgate's history: hourly readings for its probes and meters, idempotent, in
bounded batches, meeting the simulator's live energy totals exactly."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.backfill import BATCH_HOURS, hourly_rows
from sentrel.simulator import energy_at
from tests.conftest import CliRunner

PASSWORD = "seed-password-for-tests"


async def _count(conn: AsyncConnection, where: str = "true") -> int:
    sql = (
        "select count(*) from telemetry t join devices d on d.id = t.device_id "
        f"where d.external_id like 'eastgate-%' and {where}"
    )
    return int((await conn.execute(text(sql))).scalar_one())


async def _seed(cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed", "--eastgate"])).exit_code == 0


async def test_backfill_writes_hourly_history_for_probes_and_meters(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(cli_runner, monkeypatch)
    result = await cli_runner.invoke(["backfill", "--eastgate", "--days", "2"])
    assert result.exit_code == 0, result.output
    assert await _count(owner_conn) > 0
    assert await _count(owner_conn, "date_trunc('hour', t.ts) <> t.ts") == 0  # on the hour
    assert (
        await _count(owner_conn, "d.external_id like '%-door-%' or d.external_id like '%-rc'") == 0
    )
    assert (
        await _count(
            owner_conn, "d.external_id like '%-rs-%' and t.channel_key = 'air.temperature'"
        )
        > 0
    )
    hours = await _count(
        owner_conn, "d.external_id = 'eastgate-f1-meter' and t.channel_key = 'energy.total'"
    )
    assert 47 <= hours <= 49
    rows = (
        await owner_conn.execute(
            text(
                "select t.ts, t.val_num from telemetry t join devices d on d.id = t.device_id "
                "where d.external_id = 'eastgate-f1-meter' and t.channel_key = 'energy.total' "
                "order by t.ts"
            )
        )
    ).all()
    values = [v for _, v in rows]
    assert values == sorted(values)
    ts, value = rows[0]
    assert value == pytest.approx(round(energy_at("eastgate-f1-meter", ts), 2))


async def test_backfill_twice_writes_nothing_more(
    cli_runner: CliRunner, owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(cli_runner, monkeypatch)
    assert (await cli_runner.invoke(["backfill", "--eastgate", "--days", "1"])).exit_code == 0
    before = await _count(owner_conn)
    assert (await cli_runner.invoke(["backfill", "--eastgate", "--days", "1"])).exit_code == 0
    assert await _count(owner_conn) == before


async def test_backfill_needs_eastgate_and_a_sane_window(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTREL_SEED_PASSWORD", PASSWORD)
    assert (await cli_runner.invoke(["seed"])).exit_code == 0
    missing = await cli_runner.invoke(["backfill", "--eastgate", "--days", "1"])
    assert missing.exit_code != 0 and "Eastgate" in missing.output
    for days in ("0", "401"):
        assert (await cli_runner.invoke(["backfill", "--eastgate", "--days", days])).exit_code != 0


def test_rows_come_a_day_at_a_time() -> None:
    from uuid import uuid4

    devices = [
        (uuid4(), uuid4(), f"eastgate-f1-rs-{i:02d}", ["air.temperature"], "Freezer 1")
        for i in range(300)
    ]
    end = datetime(2026, 11, 29, tzinfo=UTC)
    batches = list(hourly_rows(devices, end - timedelta(days=3), end, now=end))
    assert len(batches) == 3
    assert all(len(b) <= BATCH_HOURS * len(devices) for b in batches)
    assert sum(len(b) for b in batches) == 3 * 24 * 300
