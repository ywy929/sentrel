"""A device's channels: copied from its type on create, kept in step when the type changes."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.catalogue.spec import ChannelSpec
from sentrel.devices.models import Channel, Device


async def create_channels(db: AsyncSession, device: Device, specs: list[ChannelSpec]) -> None:
    db.add_all(
        Channel(
            tenant_id=device.tenant_id,
            device_id=device.id,
            key=spec.key,
            data_type=spec.data_type,
            unit=spec.unit,
        )
        for spec in specs
    )
    await db.flush()


# The type's declared channels as a relation: unnest(keys, data_types, units) AS s.
_SPECS = (
    "unnest(cast(:keys as text[]), cast(:data_types as text[]), cast(:units as text[])) "
    "AS s(key, data_type, unit)"
)
_LIVE_DEVICES = "d.device_type_id = :type_id AND d.deleted_at IS NULL"

_DELETE_UNDECLARED = text(
    "DELETE FROM channels c USING devices d "
    f"WHERE c.device_id = d.id AND {_LIVE_DEVICES} "
    "AND c.key <> ALL(cast(:keys as text[]))"
)
_UPDATE_CHANGED = text(
    "UPDATE channels c SET data_type = s.data_type, unit = s.unit "
    f"FROM devices d, {_SPECS} "
    f"WHERE c.device_id = d.id AND {_LIVE_DEVICES} AND c.key = s.key "
    "AND (c.data_type, c.unit) IS DISTINCT FROM (s.data_type, s.unit)"
)
_INSERT_MISSING = text(
    "INSERT INTO channels (id, tenant_id, device_id, key, data_type, unit) "
    "SELECT gen_random_uuid(), d.tenant_id, d.id, s.key, s.data_type, s.unit "
    f"FROM devices d CROSS JOIN {_SPECS} "
    f"WHERE {_LIVE_DEVICES} "
    "ON CONFLICT (device_id, key) DO NOTHING"
)


async def resync_channels(db: AsyncSession, device_type_id: UUID, specs: list[ChannelSpec]) -> None:
    """Make every live device of the type carry exactly ``specs``: three set-based statements.

    The caller holds the type row ``FOR UPDATE``; device create reads it ``FOR SHARE``, so no
    device of this type is created while the statements run, and none ends with a mix.
    Soft-deleted devices keep the channels they had.
    """
    params = {
        "type_id": device_type_id,
        "keys": [s.key for s in specs],
        "data_types": [s.data_type for s in specs],
        "units": [s.unit for s in specs],
    }
    await db.execute(_DELETE_UNDECLARED, params)
    await db.execute(_UPDATE_CHANGED, params)
    await db.execute(_INSERT_MISSING, params)
