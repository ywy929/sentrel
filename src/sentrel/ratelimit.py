"""Per-principal call rate limits, counted in Postgres so they hold across API instances.

One ``rate_counters`` row per tenant, principal, purpose and minute. Phase 7's upload limiter
(``sentrel.blobs.ratelimit``) keeps its own table.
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


async def take(
    db: AsyncSession,
    tenant_id: UUID,
    principal_id: UUID,
    purpose: str,
    now: datetime,
    *,
    limit: int,
) -> int | None:
    """Count one call: ``None`` if it is within ``limit`` this minute, else the seconds to wait.

    Runs in the caller's tenant transaction. ``now`` must be timezone-aware.
    """
    minute = now.replace(second=0, microsecond=0)
    await db.execute(_PRUNE, {"cutoff": now - KEEP})
    count = (
        await db.execute(
            _COUNT,
            {
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "purpose": purpose,
                "minute": minute,
            },
        )
    ).scalar_one()
    if count <= limit:
        return None
    wait = (minute + _MINUTE - now).total_seconds()
    return max(1, int(wait) + (wait % 1 > 0))
