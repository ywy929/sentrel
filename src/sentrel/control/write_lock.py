"""The per-site write lock: read it, and change it with an audit row.

Always read through the caller's tenant session, never a system session.
"""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.changes.record import record
from sentrel.control.models import SiteWriteLockEvent
from sentrel.hierarchy.models import Site
from sentrel.identity.deps import tenant_id_of
from sentrel.identity.principal import Principal

logger = logging.getLogger("sentrel.control.write_lock")


async def site_is_locked(db: AsyncSession, site_id: UUID, *, for_share: bool) -> bool | None:
    """Whether the live site is write-locked, or ``None`` when there is no live site.

    ``for_share`` takes a ``FOR SHARE`` lock on the row, so the answer holds until the
    transaction ends: a concurrent change of the lock waits for it.
    """
    stmt = select(Site.write_locked).where(Site.id == site_id, Site.deleted_at.is_(None))
    if for_share:
        stmt = stmt.with_for_update(read=True, of=Site)
    return (await db.execute(stmt)).scalar_one_or_none()


async def set_write_lock(db: AsyncSession, site: Site, locked: bool, principal: Principal) -> None:
    """Set the flag on a site already read ``FOR UPDATE`` and record the event."""
    tenant_id = tenant_id_of(principal)
    before = site.write_locked
    site.write_locked = locked
    # The lock events stay as they are; the change history mirrors a real change.
    record(
        db,
        principal,
        entity="site",
        entity_id=site.id,
        site_id=site.id,
        field="writeLocked",
        before=before,
        after=locked,
    )
    db.add(
        SiteWriteLockEvent(
            tenant_id=tenant_id,
            site_id=site.id,
            locked_before=before,
            locked_after=locked,
            changed_by_user_id=principal.id if principal.kind == "user" else None,
            changed_by_principal_id=principal.id if principal.kind == "service" else None,
        )
    )
    await db.flush()
    logger.info(
        "site write lock changed",
        extra={
            "tenant_id": str(tenant_id),
            "site_id": str(site.id),
            "locked_before": before,
            "locked_after": locked,
            "principal_id": str(principal.id),
        },
    )
