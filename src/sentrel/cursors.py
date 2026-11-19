"""Opaque list cursors: url-safe base64 of a text key; a malformed one is ``400 invalid_cursor``."""

import base64
import binascii

from sentrel.errors import BadRequest


def invalid_cursor() -> BadRequest:
    return BadRequest("invalid_cursor", "The cursor is not valid")


def encode_cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode("ascii")


def decode_cursor(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except (ValueError, binascii.Error):  # UnicodeError is a ValueError
        raise invalid_cursor() from None
