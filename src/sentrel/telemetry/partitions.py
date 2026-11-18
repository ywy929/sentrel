"""Monthly partitions of ``telemetry``, created on demand.

``ensure_months`` runs ``sentrel_ensure_telemetry_partition`` in its own short transaction on
its own connection, never inside the caller's: creating a partition locks the parent table,
and that lock must be released at once rather than held for the rest of a request. Months
already ensured by this process are skipped, so the common case costs nothing.
"""

from datetime import date

from sqlalchemy import text

from sentrel.db.engine import get_engine

_ENSURE = text("SELECT sentrel_ensure_telemetry_partition(:month)")

_ensured: set[date] = set()


def month_of(day: date) -> date:
    """The first day of ``day``'s month: the key of its partition."""
    return day.replace(day=1)


async def ensure_months(months: set[date]) -> None:
    """Make sure a partition exists for each month (any day in the month will do)."""
    missing = sorted({month_of(m) for m in months} - _ensured)
    if not missing:
        return
    async with get_engine().begin() as conn:
        for month in missing:
            await conn.execute(_ENSURE, {"month": month})
    _ensured.update(missing)


def reset_cache() -> None:
    """Forget which months were ensured (tests drop partitions and switch databases)."""
    _ensured.clear()
