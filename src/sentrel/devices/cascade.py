"""Soft-deleting devices, and the self_reporting gateways that exist only for them."""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, update
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.alarms.store import clear_for_targets
from sentrel.control.models import ZoneSchedule
from sentrel.devices.models import Device, Gateway


@dataclass
class DeletedTargets:
    """The devices and gateways one cascade soft-deleted: the targets whose alarms it clears."""

    device_ids: set[UUID] = field(default_factory=set)
    gateway_ids: set[UUID] = field(default_factory=set)

    async def clear_alarms(self, db: AsyncSession, now: datetime) -> None:
        """Clear their open alarms (``target_deleted``), once, after every row lock is held."""
        await clear_for_targets(
            db,
            device_ids=self.device_ids,
            gateway_ids=self.gateway_ids,
            reason="target_deleted",
            now=now,
        )


async def soft_delete_devices(
    db: AsyncSession, condition: ColumnElement[bool], now: datetime
) -> DeletedTargets:
    """Soft-delete the live devices matching ``condition``, then their self_reporting gateways.

    Devices before gateways, the same order as a single device delete, so two cascades that
    meet on one device lock its rows in the same order and cannot deadlock. Returns what was
    deleted; the caller adds anything else it deletes and then calls ``clear_alarms``.
    """
    deleted = DeletedTargets()
    rows = (
        await db.execute(
            update(Device)
            .where(Device.deleted_at.is_(None), condition)
            .values(deleted_at=now)
            .returning(Device.id, Device.gateway_id)
        )
    ).all()
    deleted.device_ids = {row.id for row in rows}
    if rows:
        deleted.gateway_ids = set(
            (
                await db.scalars(
                    update(Gateway)
                    .where(
                        Gateway.id.in_({row.gateway_id for row in rows}),
                        Gateway.kind == "self_reporting",
                        Gateway.deleted_at.is_(None),
                    )
                    .values(deleted_at=now)
                    .returning(Gateway.id)
                )
            ).all()
        )
    return deleted


async def soft_delete_schedules(
    db: AsyncSession, condition: ColumnElement[bool], now: datetime
) -> None:
    """Soft-delete the live zone schedules matching ``condition``: a removed zone has none."""
    await db.execute(
        update(ZoneSchedule)
        .where(ZoneSchedule.deleted_at.is_(None), condition)
        .values(deleted_at=now)
    )
