"""Monthly partitions of ``telemetry``, created on demand.

``ensure_months`` runs ``sentrel_ensure_telemetry_partition`` in its own short transaction on
its own connection, never inside the caller's: creating a partition takes an ACCESS EXCLUSIVE
lock on the parent table, and that lock must be released at once rather than held for the
rest of a request. That connection comes from the unpooled DDL engine, not the request pool:
the caller already holds a pooled connection, and many cold ingests each waiting for a second
one would exhaust the pool. Months already ensured by this process are skipped, so the common
case costs nothing; the app warms the current and next month at startup.

Call it before the caller's transaction touches ``telemetry`` at all. Any lock that
transaction holds on the parent (even from a plain read) blocks the creation on the second
connection, and Postgres cannot see that wait as a deadlock. ``lock_timeout`` bounds it: the
call gives up with ``503 telemetry_busy`` instead of hanging.
"""

from datetime import date, timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from sentrel.db.engine import get_ddl_engine
from sentrel.errors import ServiceUnavailable

LOCK_TIMEOUT_MS = 5000
_LOCK_NOT_AVAILABLE = "55P03"

_ENSURE = text("SELECT sentrel_ensure_telemetry_partition(:month)")

_ensured: set[date] = set()


def month_of(day: date) -> date:
    """The first day of ``day``'s month: the key of its partition."""
    return day.replace(day=1)


def is_ensured(month: date) -> bool:
    return month_of(month) in _ensured


async def ensure_months(months: set[date]) -> None:
    """Make sure a partition exists for each month (any day in the month will do).

    Must run before the caller's transaction has touched ``telemetry``. Raises
    ``ServiceUnavailable("telemetry_busy")`` when the parent stays locked longer than
    ``LOCK_TIMEOUT_MS``; no month is then recorded as ensured.
    """
    missing = sorted({month_of(m) for m in months} - _ensured)
    if not missing:
        return
    try:
        async with get_ddl_engine().begin() as conn:
            await conn.execute(text(f"SET LOCAL lock_timeout = {int(LOCK_TIMEOUT_MS)}"))
            for month in missing:
                await conn.execute(_ENSURE, {"month": month})
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise ServiceUnavailable(
            "telemetry_busy", "Telemetry storage is busy; retry shortly"
        ) from exc
    _ensured.update(missing)


def current_and_next_month(today: date) -> set[date]:
    """The months the app ensures at startup."""
    current = month_of(today)
    return {current, month_of(current + timedelta(days=32))}


def reset_cache() -> None:
    """Forget which months were ensured (tests drop partitions and switch databases)."""
    _ensured.clear()
