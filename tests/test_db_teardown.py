"""The per-test cleanup waits out a lock held by a straggler instead of failing the next test."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import _truncate_all


async def test_truncate_retries_until_a_competing_lock_is_released(
    owner_engine: AsyncEngine,
) -> None:
    async def hold_lock() -> None:
        async with owner_engine.connect() as conn:
            await conn.execute(text("begin"))
            await conn.execute(text("lock table tenants in access share mode"))
            await asyncio.sleep(3)  # longer than one lock_timeout (2 s)
            await conn.execute(text("commit"))

    holder = asyncio.create_task(hold_lock())
    await asyncio.sleep(0.5)
    await _truncate_all(owner_engine)  # first attempt times out on the lock, a retry succeeds
    await holder
