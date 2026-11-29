from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints, TypeAdapter
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """Base model: camelCase on the wire, snake_case in Python."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class CamelPatchModel(CamelModel):
    """A PATCH body: unknown fields (a slug, a siteId) are a 422, not silently ignored."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


Slug = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", min_length=3, max_length=40)
]
"""A tenant or site slug: lowercase letters and digits in hyphen-separated runs, 3 to 40 long."""

STORABLE_TEXT_MESSAGE = "must not contain NUL characters or unpaired surrogates"


def storable_text(value: str) -> str:
    """``value`` if Postgres can store it as text, else ``ValueError``.

    Postgres text holds no NUL and only valid UTF-8, yet a JSON string can carry a NUL or an
    unpaired surrogate escape. The message is fixed and never echoes the input, which may
    itself be unencodable.
    """
    if "\x00" in value:
        raise ValueError(STORABLE_TEXT_MESSAGE)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(STORABLE_TEXT_MESSAGE) from None
    return value


StorableText = Annotated[str, AfterValidator(storable_text)]
"""Free text that is stored as is: no NUL, no unpaired surrogate."""


NAME_MAX_LENGTH = 80

Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX_LENGTH),
    AfterValidator(storable_text),
]
"""A display name (tenant, site, zone, user): stored stripped, 1 to 80 characters after that."""

DESCRIPTION_MAX_LENGTH = 1000

Description = Annotated[StorableText, StringConstraints(max_length=DESCRIPTION_MAX_LENGTH)]
"""Free descriptive text (zone, device type): at most 1000 characters, stored as is."""

NOTE_MAX_LENGTH = 500
Note = Annotated[StorableText, StringConstraints(max_length=NOTE_MAX_LENGTH)]
"""Why a change was made, kept on the change history's rows: at most 500 characters."""

name_adapter: TypeAdapter[str] = TypeAdapter(Name)
"""Validates a ``Name`` outside a request body (the CLI)."""


class Page[T](CamelModel):
    """One page of a list route: ``{items, nextCursor}``. ``nextCursor`` is null on the last."""

    items: list[T]
    next_cursor: str | None = None
