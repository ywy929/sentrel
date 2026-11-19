"""The one ingest path every lane uses: validate samples, write history, advance latest values.

1. Drop a whole sample whose timestamp is outside the window; drop a reading whose key the
   device does not declare, or whose value does not coerce to the channel's data type.
2. Within a request the first ``(key, ts)`` wins; later repeats count as duplicates.
3. Make sure a partition exists for every month the kept rows fall in.
4. Insert the history rows in one statement, ignoring conflicts. ``accepted`` counts the rows
   actually inserted, so a resent batch reports every value as a duplicate.
5. Upsert the newest kept row per key into ``telemetry_latest``, only where it is newer than
   what is stored, so an out-of-order sample never moves the latest value backwards.

Rows travel as parallel arrays through ``unnest``: one statement per table whatever the batch
size, far below the driver's parameter limit.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.catalogue.models import DeviceType
from sentrel.catalogue.spec import DataType
from sentrel.devices.models import Channel, Device
from sentrel.telemetry.partitions import ensure_months, month_of
from sentrel.telemetry.values import columns

FUTURE_SKEW = timedelta(hours=1)
MAX_AGE = timedelta(days=90)

DropReason = Literal["unknown_channel", "invalid_value", "future_timestamp", "stale_timestamp"]


@dataclass(frozen=True)
class Sample:
    ts: datetime
    readings: Mapping[str, object]


@dataclass(frozen=True)
class Dropped:
    ts: datetime
    key: str | None  # None when the whole sample was dropped for its timestamp
    reason: DropReason


@dataclass(frozen=True)
class IngestResult:
    accepted: int
    duplicates: int
    dropped: list[Dropped]


@dataclass(frozen=True)
class _Row:
    key: str
    ts: datetime
    val_num: float | None
    val_bool: bool | None
    val_str: str | None


# unnest(...) WITH ORDINALITY keeps the order the rows were sorted in Python.
_ROWS = (
    "unnest(cast(:keys as text[]), cast(:ts as timestamptz[]), cast(:nums as float8[]), "
    "cast(:bools as boolean[]), cast(:strs as text[])) "
    "WITH ORDINALITY AS r(channel_key, ts, val_num, val_bool, val_str, ord)"
)
_COLUMNS = "tenant_id, device_id, channel_key, ts, val_num, val_bool, val_str"
_SELECT_ROWS = (
    "SELECT cast(:tenant_id as uuid), cast(:device_id as uuid), "
    f"r.channel_key, r.ts, r.val_num, r.val_bool, r.val_str FROM {_ROWS} ORDER BY r.ord"
)

_INSERT_HISTORY = text(
    f"INSERT INTO telemetry ({_COLUMNS}) {_SELECT_ROWS} "
    "ON CONFLICT DO NOTHING RETURNING channel_key, ts"
)
_UPSERT_LATEST = text(
    f"INSERT INTO telemetry_latest ({_COLUMNS}) {_SELECT_ROWS} "
    "ON CONFLICT (device_id, channel_key) DO UPDATE SET "
    "ts = EXCLUDED.ts, val_num = EXCLUDED.val_num, val_bool = EXCLUDED.val_bool, "
    "val_str = EXCLUDED.val_str "
    "WHERE EXCLUDED.ts > telemetry_latest.ts"
)


def _params(tenant_id: UUID, device_id: UUID, rows: Sequence[_Row]) -> dict[str, object]:
    return {
        "tenant_id": tenant_id,
        "device_id": device_id,
        "keys": [r.key for r in rows],
        "ts": [r.ts for r in rows],
        "nums": [r.val_num for r in rows],
        "bools": [r.val_bool for r in rows],
        "strs": [r.val_str for r in rows],
    }


async def ingest_samples(
    db: AsyncSession, *, device: Device, samples: Sequence[Sample], now: datetime
) -> IngestResult:
    """Store ``samples`` for ``device``. ``db`` is the caller's tenant-scoped transaction.

    Partitions are ensured on a separate connection before the first write, so ``db`` must
    not have touched ``telemetry`` earlier in its transaction (no earlier read, no earlier
    call to this function): a lock it holds on the parent would block partition creation,
    which then fails with ``503 telemetry_busy`` after ``partitions.LOCK_TIMEOUT_MS``.

    The device's type row is read ``FOR SHARE`` first and stays locked until ``db`` commits.
    A type change holds that row ``FOR UPDATE`` while it resyncs channels and deletes stale
    latest values, so it waits for in-flight ingests (and they for it) at the type row,
    rather than the two locking latest rows in opposite orders and deadlocking.
    """
    if now.tzinfo is None:
        raise ValueError("now must carry a time zone")
    await db.execute(
        select(DeviceType.id)
        .where(DeviceType.id == device.device_type_id)
        .with_for_update(read=True)
    )
    channel_rows = await db.execute(
        select(Channel.key, Channel.data_type).where(Channel.device_id == device.id)
    )
    data_types = {key: cast(DataType, data_type) for key, data_type in channel_rows}

    dropped: list[Dropped] = []
    kept: dict[tuple[str, datetime], _Row] = {}
    repeats = 0
    for sample in samples:
        if sample.ts.tzinfo is None:
            raise ValueError("sample timestamps must carry a time zone")
        ts = sample.ts.astimezone(UTC)
        if ts > now + FUTURE_SKEW:
            dropped.append(Dropped(sample.ts, None, "future_timestamp"))
            continue
        if ts < now - MAX_AGE:
            dropped.append(Dropped(sample.ts, None, "stale_timestamp"))
            continue
        for key, value in sample.readings.items():
            data_type = data_types.get(key)
            if data_type is None:
                dropped.append(Dropped(sample.ts, key, "unknown_channel"))
                continue
            try:
                cols = columns(value, data_type)
            except ValueError:
                dropped.append(Dropped(sample.ts, key, "invalid_value"))
                continue
            if (key, ts) in kept:
                repeats += 1
                continue
            kept[(key, ts)] = _Row(
                key,
                ts,
                cast(float | None, cols["val_num"]),
                cast(bool | None, cols["val_bool"]),
                cast(str | None, cols["val_str"]),
            )

    if not kept:
        return IngestResult(accepted=0, duplicates=repeats, dropped=dropped)

    await ensure_months({month_of(ts.date()) for _, ts in kept})

    # Sorted rows give concurrent writers of overlapping rows one lock order.
    history = sorted(kept.values(), key=lambda r: (r.key, r.ts))
    inserted = await db.execute(_INSERT_HISTORY, _params(device.tenant_id, device.id, history))
    accepted = len(inserted.all())

    newest: dict[str, _Row] = {}
    for row in history:  # ascending ts within each key, so the last one wins
        newest[row.key] = row
    latest = [newest[key] for key in sorted(newest)]
    await db.execute(_UPSERT_LATEST, _params(device.tenant_id, device.id, latest))

    return IngestResult(
        accepted=accepted, duplicates=repeats + len(kept) - accepted, dropped=dropped
    )
