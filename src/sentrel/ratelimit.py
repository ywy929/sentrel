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
    "SELECT coalesce(sum(count), 0), min(minute) FROM rate_counters "
    "WHERE tenant_id = :tenant_id AND principal_id = :principal_id AND purpose = :purpose "
    "AND minute > :after"
)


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
    """Count one call: ``None`` if it is within ``limit`` for the ``window`` ending this
    minute, else the seconds until the oldest counted minute leaves the window.

    ``window`` is whole minutes, at most ``KEEP``. Runs in the caller's tenant transaction.
    ``now`` must be timezone-aware.
    """
    if not _MINUTE <= window <= KEEP or window % _MINUTE:
        raise ValueError("window must be whole minutes, from one minute to KEEP")
    minute = now.replace(second=0, microsecond=0)
    key = {"tenant_id": tenant_id, "principal_id": principal_id, "purpose": purpose}
    await db.execute(_PRUNE, {"cutoff": now - KEEP})
    count = (await db.execute(_COUNT, {**key, "minute": minute})).scalar_one()
    oldest = minute
    if window > _MINUTE:
        count, oldest = (await db.execute(_WINDOW, {**key, "after": minute - window})).one()
    if count <= limit:
        return None
    wait = (oldest + window - now).total_seconds()
    return max(1, int(wait) + (wait % 1 > 0))
