"""Command specifications: what a device type says its devices accept."""

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from sentrel.schemas import CamelModel, StorableText, storable_text

NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"

MAX_COMMANDS = 20
MAX_PARAMS = 10
MAX_DESCRIPTION_LENGTH = 200

ParamType = Literal["number", "integer", "boolean"]


class CommandInvalid(Exception):
    """A command request that its device type does not allow.

    ``field`` is the path relative to the command: ``name`` or ``params.<key>``.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


class ParamSpec(CamelModel):
    key: Annotated[str, Field(pattern=NAME_PATTERN)]
    data_type: ParamType
    min: Annotated[float, Field(allow_inf_nan=False)] | None = None
    max: Annotated[float, Field(allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def _bounds(self) -> Self:
        if self.data_type == "boolean" and (self.min is not None or self.max is not None):
            raise ValueError("min and max apply only to number and integer parameters")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not exceed max")
        return self


def _unique_param_keys(params: list[ParamSpec]) -> list[ParamSpec]:
    duplicates = sorted(key for key, n in Counter(p.key for p in params).items() if n > 1)
    if duplicates:
        raise ValueError(f"duplicate parameter key: {', '.join(duplicates)}")
    return params


class CommandSpec(CamelModel):
    name: Annotated[str, Field(pattern=NAME_PATTERN)]
    params: Annotated[
        list[ParamSpec], Field(max_length=MAX_PARAMS), AfterValidator(_unique_param_keys)
    ] = []
    description: Annotated[StorableText, Field(max_length=MAX_DESCRIPTION_LENGTH)] | None = None


def _unique_names(commands: list[CommandSpec]) -> list[CommandSpec]:
    duplicates = sorted(key for key, n in Counter(c.name for c in commands).items() if n > 1)
    if duplicates:
        raise ValueError(f"duplicate command name: {', '.join(duplicates)}")
    return commands


Commands = Annotated[
    list[CommandSpec],
    Field(max_length=MAX_COMMANDS),
    AfterValidator(_unique_names),
]


def _check_param(spec: ParamSpec, value: object) -> bool | int | float:
    field = f"params.{spec.key}"
    if spec.data_type == "boolean":
        if not isinstance(value, bool):
            raise CommandInvalid(field, "must be a boolean")
        return value
    # A bool is an int in Python, but never a number here.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CommandInvalid(
            field, f"must be {'an integer' if spec.data_type == 'integer' else 'a number'}"
        )
    if spec.data_type == "integer":
        if isinstance(value, float):
            if not value.is_integer():  # also false for NaN and infinity
                raise CommandInvalid(field, "must be an integer")
            value = int(value)
        number: int | float = value
    else:
        number = value
    try:
        measured = float(number)
    except OverflowError:
        raise CommandInvalid(field, "must be a finite number") from None
    if spec.data_type == "number":
        number = measured
    if not math.isfinite(measured):
        raise CommandInvalid(field, "must be a finite number")
    if spec.min is not None and measured < spec.min:
        raise CommandInvalid(field, f"must be at least {spec.min:g}")
    if spec.max is not None and measured > spec.max:
        raise CommandInvalid(field, f"must be at most {spec.max:g}")
    return number


def validate_command(
    specs: Sequence[CommandSpec], name: str, params: Mapping[str, object]
) -> dict[str, object]:
    """The normalised parameters of ``name`` if the device type allows it, else ``CommandInvalid``.

    An integer given for a number parameter becomes a float.
    """
    spec = next((s for s in specs if s.name == name), None)
    if spec is None:
        raise CommandInvalid("name", f"unknown command: {name}")
    declared = {p.key: p for p in spec.params}
    for key in params:
        if key not in declared:
            # An undeclared key is caller input: name it only when it is safe to echo.
            try:
                storable_text(key)
            except ValueError:
                raise CommandInvalid("params", "unknown parameter") from None
            raise CommandInvalid(f"params.{key}", "unknown parameter")
    out: dict[str, object] = {}
    for key, param in declared.items():
        if key not in params:
            raise CommandInvalid(f"params.{key}", "is required")
        out[key] = _check_param(param, params[key])
    return out
