"""FastAPI dependencies: one transaction per request.

``scope="function"`` ends the dependency when the handler returns and before the response is
sent, so the commit happens first and a failed commit becomes an error response. If the
handler raises, the exception passes through the ``async with`` and the transaction rolls back.
"""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.db.session import system_session


async def system_db() -> AsyncIterator[AsyncSession]:
    async with system_session() as session:
        yield session


SystemDb = Annotated[AsyncSession, Depends(system_db, scope="function")]
