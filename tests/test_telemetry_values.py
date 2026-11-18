"""Value coercion: by the channel's declared type, never by the Python type of the input."""

from typing import Any

import pytest

from sentrel.telemetry.values import coerce, columns, from_columns


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1, 1.0), (1.5, 1.5), ("12.5", 12.5), (" 3 ", 3.0), (-0.25, -0.25), ("1e3", 1000.0)],
)
def test_number_accepts(value: object, expected: float) -> None:
    result = coerce(value, "number")
    assert result == expected
    assert type(result) is float


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        "abc",
        "",
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "1e309",
        10**400,
        None,
        {},
        [],
        {"v": 1},
        [1],
    ],
)
def test_number_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        coerce(value, "number")


@pytest.mark.parametrize(
    ("value", "expected"),
    [(3, 3), (3.0, 3), ("4", 4), (" -7 ", -7), (2**53, 2**53), (-(2**53), -(2**53))],
)
def test_integer_accepts(value: object, expected: int) -> None:
    result = coerce(value, "integer")
    assert result == expected
    assert type(result) is int


@pytest.mark.parametrize(
    "value",
    [3.5, 2**53 + 1, -(2**53) - 1, 1e300, True, "4.2", "abc", "", float("nan"), None, {}, []],
)
def test_integer_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        coerce(value, "integer")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (0, False),
        (1, True),
        ("TRUE", True),
        (" false ", False),
        ("1", True),
        ("0", False),
    ],
)
def test_boolean_accepts(value: object, expected: bool) -> None:
    assert coerce(value, "boolean") is expected


@pytest.mark.parametrize("value", [2, -1, "yes", "", None, 0.5, 1.0, {}, []])
def test_boolean_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        coerce(value, "boolean")


def test_string_accepts_up_to_1000_and_rejects_1001_and_non_strings() -> None:
    assert coerce("x" * 1000, "string") == "x" * 1000
    assert coerce("", "string") == ""
    assert coerce("café \U0001f9ca", "string") == "café \U0001f9ca"
    rejected: list[Any] = [
        "x" * 1001,
        "x" * 10_000,
        "a\x00b",  # Postgres text cannot hold NUL
        "\ud800",  # a lone surrogate cannot be encoded as UTF-8
        "ok\udfff",
        1,
        1.5,
        True,
        None,
        {},
        [],
        {"a": "b"},
    ]
    for value in rejected:
        with pytest.raises(ValueError):
            coerce(value, "string")


def test_columns_pick_by_declared_type_not_python_type() -> None:
    assert columns(1, "boolean") == {"val_num": None, "val_bool": True, "val_str": None}
    assert columns("12.5", "number") == {"val_num": 12.5, "val_bool": None, "val_str": None}
    assert columns("4", "integer") == {"val_num": 4.0, "val_bool": None, "val_str": None}
    assert columns("ok", "string") == {"val_num": None, "val_bool": None, "val_str": "ok"}
    with pytest.raises(ValueError):
        columns(True, "number")


def test_from_columns_reads_integers_back_as_int() -> None:
    integer = from_columns(4.0, None, None, "integer")
    assert integer == 4 and type(integer) is int
    number = from_columns(4.0, None, None, "number")
    assert number == 4.0 and type(number) is float
    assert from_columns(None, False, None, "boolean") is False
    assert from_columns(None, None, "ok", "string") == "ok"
    assert from_columns(None, None, None, "number") is None


def test_from_columns_never_truncates_and_ignores_other_types_columns() -> None:
    """A row written under an older data type is read back as absent, never reshaped: 21.5
    stored for a number channel now declared integer is None, not 21."""
    assert from_columns(21.5, None, None, "integer") is None
    assert from_columns(None, True, None, "integer") is None
    assert from_columns(None, True, None, "number") is None
    assert from_columns(1.0, None, None, "boolean") is None
    assert from_columns(None, None, "ok", "number") is None
    assert from_columns(3.0, None, None, "string") is None
