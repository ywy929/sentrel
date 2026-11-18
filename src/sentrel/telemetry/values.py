"""Reading values: coerced by the channel's declared data type, never by the input's Python type.

Each data type is stored in exactly one column: ``number`` and ``integer`` in ``val_num``
(every integer is bounded by 2^53, so a double holds it exactly), ``boolean`` in ``val_bool``,
``string`` in ``val_str``.
"""

import math
import re

from sentrel.catalogue.spec import DataType

MAX_INTEGER = 2**53
MAX_STRING_LENGTH = 1000

Value = float | int | bool | str
Columns = dict[str, float | bool | str | None]

_INTEGER_STRING = re.compile(r"[+-]?[0-9]+")
_BOOLEAN_STRINGS = {"true": True, "false": False, "1": True, "0": False}


def _number(value: object) -> float:
    if isinstance(value, bool):
        raise ValueError("a boolean is not a number")
    if isinstance(value, int | float):
        try:
            result = float(value)
        except OverflowError:
            raise ValueError("number out of range") from None
    elif isinstance(value, str):
        try:
            result = float(value.strip())
        except ValueError:
            raise ValueError("not a number") from None
    else:
        raise ValueError("not a number")
    if not math.isfinite(result):
        raise ValueError("number must be finite")
    return result


def _integer(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("a boolean is not an integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError("not an integer")
        result = int(value)
    elif isinstance(value, str):
        text = value.strip()
        # Anything longer cannot be within 2^53, so never hand int() a huge string.
        if len(text) > 20 or not _INTEGER_STRING.fullmatch(text):
            raise ValueError("not an integer")
        result = int(text)
    else:
        raise ValueError("not an integer")
    if abs(result) > MAX_INTEGER:
        raise ValueError("integer out of range")
    return result


def _boolean(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return value == 1
    if isinstance(value, str):
        found = _BOOLEAN_STRINGS.get(value.strip().lower())
        if found is not None:
            return found
    raise ValueError("not a boolean")


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("not a string")
    if len(value) > MAX_STRING_LENGTH:
        raise ValueError("string too long")
    # Postgres text cannot hold NUL, and the driver cannot encode a lone surrogate (which
    # json.loads accepts from "\ud800"); either would abort the whole ingest transaction.
    if "\x00" in value:
        raise ValueError("string contains NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("string is not valid UTF-8") from None
    return value


def coerce(value: object, data_type: DataType) -> Value:
    """``value`` as ``data_type``, or ``ValueError``. ``null``, objects, and lists never pass."""
    if data_type == "number":
        return _number(value)
    if data_type == "integer":
        return _integer(value)
    if data_type == "boolean":
        return _boolean(value)
    if data_type == "string":
        return _string(value)
    raise ValueError(f"unknown data type: {data_type}")


def columns(value: object, data_type: DataType) -> Columns:
    """The storage columns for ``value``, chosen by ``data_type``. Raises like ``coerce``."""
    coerced = coerce(value, data_type)
    out: Columns = {"val_num": None, "val_bool": None, "val_str": None}
    if data_type in ("number", "integer"):
        out["val_num"] = float(coerced)
    elif data_type == "boolean":
        out["val_bool"] = coerced
    else:
        out["val_str"] = coerced
    return out


def from_columns(
    val_num: float | None, val_bool: bool | None, val_str: str | None, data_type: DataType
) -> Value | None:
    """The stored value read back as ``data_type`` (integers as ``int``); ``None`` if absent.

    Only the declared type's column is read, so a value stored under an earlier data type is
    absent rather than reshaped. A non-integral number read as ``integer`` is ``None``, never
    truncated.
    """
    if data_type == "integer":
        if val_num is None or not math.isfinite(val_num) or not val_num.is_integer():
            return None
        return int(val_num)
    if data_type == "number":
        return val_num
    if data_type == "boolean":
        return val_bool
    return val_str
