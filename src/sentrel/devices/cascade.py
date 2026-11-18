"""Soft-deleting devices, and the self_reporting gateways that exist only for them."""

from datetime import datetime

from sqlalchemy import ColumnElement, update
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.devices.models import Device, Gateway


async def soft_delete_devices(
    db: AsyncSession, condition: ColumnElement[bool], now: datetime
) -> None:
    """Soft-delete the live devices matching ``condition``, then their self_reporting gateways.

    Devices before gateways, the same order as a single device delete, so two cascades that
    meet on one device lock its rows in the same order and cannot deadlock.
    """
    gateway_ids = (
        await db.scalars(
            update(Device)
            .where(Device.deleted_at.is_(None), condition)
            .values(deleted_at=now)
            .returning(Device.gateway_id)
        )
    ).all()
    if gateway_ids:
        await db.execute(
            update(Gateway)
            .where(
                Gateway.id.in_(set(gateway_ids)),
                Gateway.kind == "self_reporting",
                Gateway.deleted_at.is_(None),
            )
            .values(deleted_at=now)
        )
