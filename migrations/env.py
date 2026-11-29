"""Alembic environment. Runs as the owner role (sentrel_owner), never as the app role.

The URL comes from ``config.attributes["database_url"]`` when a caller supplies one (tests),
otherwise from SENTREL_MIGRATION_DATABASE_URL via ``Settings``.
"""

import asyncio

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import sentrel.alarms.models  # noqa: F401  (registers tables on Base.metadata)
import sentrel.catalogue.models  # noqa: F401
import sentrel.changes.models  # noqa: F401
import sentrel.control.models  # noqa: F401
import sentrel.devices.models  # noqa: F401
import sentrel.events.models  # noqa: F401
import sentrel.hierarchy.models  # noqa: F401
import sentrel.identity.models  # noqa: F401
import sentrel.telemetry.models  # noqa: F401
import sentrel.telemetry.receptions  # noqa: F401
import sentrel.tenancy.models  # noqa: F401
import sentrel.vendors.models  # noqa: F401
from sentrel.db.base import Base
from sentrel.settings import Settings

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    url = config.attributes.get("database_url")
    return str(url) if url else Settings().migration_database_url


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _run_online() -> None:
    engine = create_async_engine(_database_url(), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(url=_database_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(_run_online())
