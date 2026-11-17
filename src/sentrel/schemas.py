from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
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
"""A tenant slug: lowercase letters and digits in hyphen-separated runs, 3 to 40 characters."""


class Page[T](CamelModel):
    """One page of a list route: ``{items, nextCursor}``. ``nextCursor`` is null on the last."""

    items: list[T]
    next_cursor: str | None = None
