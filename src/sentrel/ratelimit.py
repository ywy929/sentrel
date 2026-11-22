"""Per-principal call rate limits, counted in Postgres so they hold across API instances.

One ``rate_counters`` row per tenant, principal, purpose and minute; a longer window sums the
minute rows inside it. Phase 7's upload limiter (``sentrel.blobs.ratelimit``) keeps its own
table.
"""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

KEEP = timedelta(hours=1)
_MINUTE = timedelta(minutes=1)

_COUNT = text(
    "INSERT INTO rate_counters (tenant_id, principal_id, purpose, minute, count) "
    "VALUES (:tenant_id, :principal_id, :purpose, :minute, 1) "
    "ON CONFLICT (tenant_id, principal_id, purpose, minute) "
    "DO UPDATE SET count = rate_counters.count + 1 "
    "RETURNING count"
)
_PRUNE = text("DELETE FROM rate_counters WHERE minute < :cutoff")
_WINDOW = text(
    "SELECT minute, count FROM rate_counters "
    "WHERE tenant_id = :tenant_id AND principal_id = :principal_id AND purpose = :purpose "
    "AND minute > :after ORDER BY minute"
)
# Serialises one principal's takes on one purpose, so two can't both read "one left".
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


def _seconds(wait: timedelta) -> int:
    whole = wait.total_seconds()
    return max(1, int(whole) + (whole % 1 > 0))


async def take(
    db: AsyncSession,
    tenant_id: UUID,
    principal_id: UUID,
    purpose: str,
    now: datetime,
    *,
    limit: int,
    window: timedelta = _MINUTE,
) -> int | None:
    """Take one call: ``None`` if it is within ``limit`` for the ``window`` ending this
    minute, else the seconds to wait.

    The one-minute window counts every call, refused ones included, and the wait is to the
    end of the minute. A longer window counts only admitted calls, so a refusal adds
    nothing, and the wait is until enough of the oldest counted minutes leave the window
    for one more call: a caller who waits that long is admitted.

    ``window`` is whole minutes, at most ``KEEP``. Runs in the caller's tenant transaction.
    ``now`` must be timezone-aware.
    """
    if not _MINUTE <= window <= KEEP or window % _MINUTE:
        raise ValueError("window must be whole minutes, from one minute to KEEP")
    minute = now.replace(second=0, microsecond=0)
    key = {"tenant_id": tenant_id, "principal_id": principal_id, "purpose": purpose}
    await db.execute(_PRUNE, {"cutoff": now - KEEP})
    if window == _MINUTE:
        count = (await db.execute(_COUNT, {**key, "minute": minute})).scalar_one()
        return None if count <= limit else _seconds(minute + _MINUTE - now)

    await db.execute(_LOCK, {"key": f"ratelimit:{tenant_id}:{principal_id}:{purpose}"})
    rows = (await db.execute(_WINDOW, {**key, "after": minute - window})).all()
    remaining = sum(count for _, count in rows)
    if remaining < limit:
        await db.execute(_COUNT, {**key, "minute": minute})
        return None
    for row_minute, count in rows:
        remaining -= count
        if remaining < limit:
            return _seconds(row_minute + window - now)
    raise ValueError("limit must be at least one")
