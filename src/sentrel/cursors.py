"""Opaque list cursors: url-safe base64 of a text key; a malformed one is ``400 invalid_cursor``."""

import base64
import binascii
from datetime import UTC, datetime

from sentrel.errors import BadRequest


def invalid_cursor() -> BadRequest:
    return BadRequest("invalid_cursor", "The cursor is not valid")


def utc_instant(value: datetime) -> datetime:
    """An aware ``from``/``to`` bound in UTC; ``400 invalid_range`` if UTC cannot represent it.

    ``AwareDatetime`` accepts ``0001-01-01T00:00:00+14:00``, whose UTC form is out of range;
    the database driver would raise ``OverflowError`` on it, so convert (and refuse) here.
    """
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise BadRequest("invalid_range", "The time is out of range") from None


def encode_cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode("ascii")


def decode_cursor(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except (ValueError, binascii.Error):  # UnicodeError is a ValueError
        raise invalid_cursor() from None
