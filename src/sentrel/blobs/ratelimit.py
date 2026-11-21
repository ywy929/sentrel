"""Per-device mint rate limit, counted in Postgres so it holds across API instances."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

KEEP = timedelta(hours=1)
_MINUTE = timedelta(minutes=1)

_COUNT = text(
    "INSERT INTO upload_mints (tenant_id, device_id, minute, count) "
    "VALUES (:tenant_id, :device_id, :minute, 1) "
    "ON CONFLICT (tenant_id, device_id, minute) DO UPDATE SET count = upload_mints.count + 1 "
    "RETURNING count"
)
_PRUNE = text("DELETE FROM upload_mints WHERE minute < :cutoff")


async def take(
    db: AsyncSession, tenant_id: UUID, device_id: UUID, now: datetime, *, limit: int = 10
) -> int | None:
    """Count one mint for the device: ``None`` if allowed, else the seconds until the next minute.

    Runs in the caller's tenant transaction. A refused call must roll that transaction back
    (the error does), so refusals are not counted. ``now`` must be timezone-aware.
    """
    minute = now.replace(second=0, microsecond=0)
    await db.execute(_PRUNE, {"cutoff": now - KEEP})
    count = (
        await db.execute(_COUNT, {"tenant_id": tenant_id, "device_id": device_id, "minute": minute})
    ).scalar_one()
    if count <= limit:
        return None
    wait = (minute + _MINUTE - now).total_seconds()
    return max(1, int(wait) + (wait % 1 > 0))
