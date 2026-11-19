"""Monthly partitions of ``telemetry`` and ``receptions``, created on demand.

``ensure_months`` runs the table's ``sentrel_ensure_*_partition`` function in its own short
transaction on its own connection, never inside the caller's: creating a partition takes an
ACCESS EXCLUSIVE lock on the parent table, and that lock must be released at once rather than
held for the rest of a request. That connection comes from the unpooled DDL engine, not the
request pool:
the caller already holds a pooled connection, and many cold ingests each waiting for a second
one would exhaust the pool. Months already ensured by this process are skipped, so the common
case costs nothing; the app warms the current and next month of each table at startup.

Call it before the caller's transaction touches the table at all. Any lock that
transaction holds on the parent (even from a plain read) blocks the creation on the second
connection, and Postgres cannot see that wait as a deadlock. ``lock_timeout`` bounds it: the
call gives up with ``503 telemetry_busy`` instead of hanging.

``drop_expired_receptions`` drops whole months of the reception log once they are older than
``RECEPTION_RETENTION``, on the same unpooled engine with the same timeout.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from sentrel.db.engine import get_ddl_engine
from sentrel.errors import ServiceUnavailable

LOCK_TIMEOUT_MS = 5000
_LOCK_NOT_AVAILABLE = "55P03"

PartitionedTable = Literal["telemetry", "receptions"]

_ENSURE: dict[PartitionedTable, str] = {
    "telemetry": "SELECT sentrel_ensure_telemetry_partition(:month)",
    "receptions": "SELECT sentrel_ensure_reception_partition(:month)",
}
_DROP_RECEPTIONS = text("SELECT name FROM sentrel_drop_reception_partitions(:cutoff) AS name")

# Reception partitions are dropped once the month's last day is more than this old.
RECEPTION_RETENTION = timedelta(days=90)

_ensured: set[tuple[PartitionedTable, date]] = set()


def month_of(day: date) -> date:
    """The first day of ``day``'s month: the key of its partition."""
    return day.replace(day=1)


def next_month(month: date) -> date:
    return month_of(month_of(month) + timedelta(days=32))


def is_ensured(month: date, table: PartitionedTable = "telemetry") -> bool:
    return (table, month_of(month)) in _ensured


@asynccontextmanager
async def _ddl_transaction() -> AsyncIterator[AsyncConnection]:
    """A short transaction on the unpooled DDL engine, bounded by ``LOCK_TIMEOUT_MS``.

    A lock wait that runs out becomes ``ServiceUnavailable("telemetry_busy")``.
    """
    try:
        async with get_ddl_engine().begin() as conn:
            await conn.execute(text(f"SET LOCAL lock_timeout = {int(LOCK_TIMEOUT_MS)}"))
            yield conn
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise ServiceUnavailable(
            "telemetry_busy", "Telemetry storage is busy; retry shortly"
        ) from exc


async def ensure_months(
    months: set[date], table: PartitionedTable = "telemetry", *, force: bool = False
) -> None:
    """Make sure ``table`` has a partition for each month (any day in the month will do).

    ``force`` skips the process cache (the maintenance route uses it, as another process may
    have dropped a partition); the months are recorded as ensured either way.

    Must run before the caller's transaction has touched ``table``. Raises
    ``ServiceUnavailable("telemetry_busy")`` when the parent stays locked longer than
    ``LOCK_TIMEOUT_MS``; no month is then recorded as ensured.
    """
    wanted = {month_of(m) for m in months}
    missing = sorted(wanted if force else wanted - {m for t, m in _ensured if t == table})
    if not missing:
        return
    ensure = text(_ENSURE[table])
    async with _ddl_transaction() as conn:
        for month in missing:
            await conn.execute(ensure, {"month": month})
    _ensured.update((table, month) for month in missing)


async def drop_expired_receptions(today: date) -> list[str]:
    """Drop every reception partition whose month ended before ``today - RECEPTION_RETENTION``.

    A month goes once its last day is more than ``RECEPTION_RETENTION`` old, never in part.
    Returns the dropped partitions' names, oldest first; a second call drops nothing.
    Raises ``ServiceUnavailable("telemetry_busy")`` like ``ensure_months``.
    """
    cutoff = today - RECEPTION_RETENTION
    async with _ddl_transaction() as conn:
        dropped = list((await conn.scalars(_DROP_RECEPTIONS, {"cutoff": cutoff})).all())
    # This process must not trust its cache for months whose partition is gone.
    _ensured.difference_update(
        {(t, m) for t, m in _ensured if t == "receptions" and next_month(m) <= cutoff}
    )
    return dropped


def current_and_next_month(today: date) -> set[date]:
    """The months the app ensures at startup."""
    current = month_of(today)
    return {current, next_month(current)}


def reset_cache() -> None:
    """Forget which months were ensured, for every table (tests drop partitions and switch
    databases)."""
    _ensured.clear()
