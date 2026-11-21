"""Opaque, strict cursors for MCP list tools.

A cursor is url-safe base64 of a JSON array: the issuing list's tag, then its parts, each
written as text. ``decode`` reads it back against the tag and part kinds the tool expects, so
one tool's cursor is refused by another; anything else is a ``ToolError``.
"""

import base64
import binascii
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sentrel.mcp.results import ToolError

BAD_CURSOR = "That cursor is not valid; call the tool again without a cursor."

Part = datetime | UUID | str | int


def encode(tag: str, *parts: Part) -> str:
    texts = [p.isoformat() if isinstance(p, datetime) else str(p) for p in parts]
    raw = json.dumps([tag, *texts])
    return base64.urlsafe_b64encode(raw.encode()).decode("ascii")


def _part(raw: Any, kind: type) -> Part:
    if not isinstance(raw, str):
        raise ValueError("not text")
    if kind is datetime:
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            raise ValueError("naive timestamp")
        return value.astimezone(UTC)
    if kind is UUID:
        return UUID(raw)
    if kind is int:
        return int(raw)
    if kind is str:
        return raw
    raise TypeError(f"unsupported cursor part {kind!r}")


def decode(cursor: str, tag: str, kinds: tuple[type, ...]) -> tuple[Any, ...]:
    """The parts of a ``tag`` cursor, one per entry of ``kinds`` (datetime, UUID, str or int)."""
    try:
        raw = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        if not isinstance(raw, list) or len(raw) != len(kinds) + 1 or raw[0] != tag:
            raise ValueError("wrong shape or tag")
        return tuple(_part(value, kind) for value, kind in zip(raw[1:], kinds, strict=True))
    except (ValueError, OverflowError, binascii.Error):  # UnicodeError is a ValueError
        raise ToolError(BAD_CURSOR) from None
