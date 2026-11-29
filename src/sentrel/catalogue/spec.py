"""Channel specifications: what a device type says its devices report."""

from collections import Counter
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from sentrel.schemas import CamelModel, storable_text

DataType = Literal["number", "integer", "boolean", "string"]

CHANNEL_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31})?$"

MAX_CHANNELS = 100

Unit = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=16),
    AfterValidator(storable_text),
]


ChannelKey = Annotated[str, Field(pattern=CHANNEL_KEY_PATTERN)]

Label = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=40),
    AfterValidator(storable_text),
]

Word = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=20),
    AfterValidator(storable_text),
]

NUMERIC = ("number", "integer")

# A declaration left unset is left out of the JSON, so a channel that declares none reads
# exactly as it did before declarations existed.
_UNSET_OMITTED = Field(exclude_if=lambda value: value is None)

# Presentation declarations (label to isRunning below) say how a console should show a channel.
# All are optional; a channel that declares none reads exactly as it did before they existed.


class ChannelSpec(CamelModel):
    key: ChannelKey
    data_type: DataType
    unit: Unit | None = None
    label: Annotated[Label | None, _UNSET_OMITTED] = None
    kind: Annotated[Literal["state", "measurement"] | None, _UNSET_OMITTED] = None
    # The words for false and true, in that order.
    state_words: Annotated[tuple[Word, Word] | None, _UNSET_OMITTED] = None
    # A figure for one closed hour or day.
    period: Annotated[Literal["hour", "day"] | None, _UNSET_OMITTED] = None
    # A running figure that restarts every day or month.
    resets: Annotated[Literal["daily", "monthly"] | None, _UNSET_OMITTED] = None
    # May be summed across devices.
    additive: Annotated[bool | None, _UNSET_OMITTED] = None
    # Another channel whose value is this one's total: "3 out of 5".
    out_of: Annotated[ChannelKey | None, _UNSET_OMITTED] = None
    quantity: Annotated[Literal["energy", "power"] | None, _UNSET_OMITTED] = None
    # Only ever grows (a meter's register); a console takes its growth, not its value.
    running_total: Annotated[bool | None, _UNSET_OMITTED] = None
    # True while the equipment is doing its job (a compressor running).
    is_running: Annotated[bool | None, _UNSET_OMITTED] = None

    @model_validator(mode="after")
    def _fits_its_data_type(self) -> Self:
        if self.state_words is not None and self.data_type != "boolean":
            raise ValueError(f"{self.key}: stateWords are only for boolean channels")
        if self.is_running and self.data_type != "boolean":
            raise ValueError(f"{self.key}: isRunning is only for boolean channels")
        numeric_only = {
            "period": self.period,
            "resets": self.resets,
            "additive": self.additive,
            "quantity": self.quantity,
            "runningTotal": self.running_total,
            "outOf": self.out_of,
        }
        if self.data_type not in NUMERIC:
            given = [name for name, value in numeric_only.items() if value is not None]
            if given:
                raise ValueError(f"{self.key}: {', '.join(given)} only for numeric channels")
        if self.running_total and self.quantity is None:
            raise ValueError(f"{self.key}: runningTotal needs a quantity")
        return self


def _consistent(channels: list[ChannelSpec]) -> list[ChannelSpec]:
    duplicates = sorted(key for key, n in Counter(c.key for c in channels).items() if n > 1)
    if duplicates:
        raise ValueError(f"duplicate channel key: {', '.join(duplicates)}")
    by_key = {c.key: c for c in channels}
    for c in channels:
        if c.out_of is None:
            continue
        total = by_key.get(c.out_of)
        if c.out_of == c.key or total is None or total.data_type not in NUMERIC:
            raise ValueError(f"{c.key}: outOf must name another numeric channel")
    running = [c.key for c in channels if c.is_running]
    if len(running) > 1:
        raise ValueError(f"isRunning is declared on more than one channel: {', '.join(running)}")
    return channels


Channels = Annotated[
    list[ChannelSpec],
    Field(min_length=1, max_length=MAX_CHANNELS),
    AfterValidator(_consistent),
]


def _unique_lead(lead: list[str]) -> list[str]:
    if len(set(lead)) != len(lead):
        raise ValueError("lead names a channel twice")
    return lead


Lead = Annotated[list[ChannelKey], Field(max_length=3), AfterValidator(_unique_lead)]
"""Up to three channels a console shows first, in order."""


def check_lead(lead: list[str], channels: list[ChannelSpec]) -> None:
    keys = {c.key for c in channels}
    missing = [k for k in lead if k not in keys]
    if missing:
        raise ValueError(f"lead names undeclared channels: {', '.join(missing)}")
