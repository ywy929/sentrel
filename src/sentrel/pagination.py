"""Cursor pagination, shared by every list route.

Rows are ordered by ``(created_at, id)``. The cursor is the url-safe base64 of
``"<iso created_at>|<uuid>"`` of the last row returned, and the next page is every row whose
``(created_at, id)`` is strictly greater, compared as a row value so rows that share a
``created_at`` are neither skipped nor repeated. Every way a cursor can be malformed is
``BadRequest("invalid_cursor")``.
"""

import base64
import binascii
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Query
from sqlalchemy import Row, Select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.errors import BadRequest

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def _invalid() -> BadRequest:
    return BadRequest("invalid_cursor", "The cursor is not valid")


def encode_cursor(created_at: datetime, row_id: UUID) -> str:
    raw = f"{created_at.isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        stamp, sep, ident = raw.partition("|")
        if not sep:
            raise ValueError("no separator")
        created_at = datetime.fromisoformat(stamp)
        if created_at.tzinfo is None:
            raise ValueError("naive timestamp")
        # Normalise here: an offset can push the instant outside datetime's range.
        return created_at.astimezone(UTC), UUID(ident)
    except (ValueError, OverflowError, binascii.Error):  # UnicodeError is a ValueError
        raise _invalid() from None


class PageParams:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
        cursor: Annotated[str | None, Query()] = None,
    ) -> None:
        self.limit = limit
        self.cursor = cursor


PageQuery = Annotated[PageParams, Depends()]


async def paginate_rows(
    session: AsyncSession,
    stmt: Select[*tuple[Any, ...]],
    model: Any,
    params: PageParams,
    *,
    newest_first: bool = False,
) -> tuple[list[Row[*tuple[Any, ...]]], str | None]:
    """Run ``stmt`` one page at a time, ordered by ``model``'s ``(created_at, id)``.

    ``stmt`` may select several entities (a join); ``model`` must be the first, and the
    cursor comes from it. Returns the result rows and the cursor for the next page, or
    ``None`` after the last one. The caller's ``stmt`` supplies filters (including
    soft-delete); ordering is added here, ascending unless ``newest_first``, which reverses the
    order and the cursor comparison.
    """
    if params.cursor is not None:
        created_at, row_id = decode_cursor(params.cursor)
        position = tuple_(model.created_at, model.id)
        after = tuple_(created_at, row_id)
        stmt = stmt.where(position < after if newest_first else position > after)
    if newest_first:
        stmt = stmt.order_by(model.created_at.desc(), model.id.desc())
    else:
        stmt = stmt.order_by(model.created_at, model.id)
    stmt = stmt.limit(params.limit + 1)
    rows = list((await session.execute(stmt)).all())
    if len(rows) <= params.limit:
        return rows, None
    rows = rows[: params.limit]
    last = rows[-1][0]
    return rows, encode_cursor(last.created_at, last.id)


async def paginate(
    session: AsyncSession,
    stmt: Select[Any],
    model: Any,
    params: PageParams,
    *,
    newest_first: bool = False,
) -> tuple[list[Any], str | None]:
    """``paginate_rows`` for a select of ``model`` alone: returns the model instances."""
    rows, next_cursor = await paginate_rows(session, stmt, model, params, newest_first=newest_first)
    return [row[0] for row in rows], next_cursor
