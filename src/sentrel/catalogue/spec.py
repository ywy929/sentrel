"""Channel specifications: what a device type says its devices report."""

from collections import Counter
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StringConstraints

from sentrel.schemas import CamelModel, storable_text

DataType = Literal["number", "integer", "boolean", "string"]

CHANNEL_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31})?$"

MAX_CHANNELS = 100

Unit = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=16),
    AfterValidator(storable_text),
]


class ChannelSpec(CamelModel):
    key: Annotated[str, Field(pattern=CHANNEL_KEY_PATTERN)]
    data_type: DataType
    unit: Unit | None = None


def _unique_keys(channels: list[ChannelSpec]) -> list[ChannelSpec]:
    duplicates = sorted(key for key, n in Counter(c.key for c in channels).items() if n > 1)
    if duplicates:
        raise ValueError(f"duplicate channel key: {', '.join(duplicates)}")
    return channels


Channels = Annotated[
    list[ChannelSpec],
    Field(min_length=1, max_length=MAX_CHANNELS),
    AfterValidator(_unique_keys),
]
