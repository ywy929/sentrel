"""The five stream events of one assistant question, and their server-sent-event encoding."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class _Event(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class ToolStart(_Event):
    type: Literal["tool_start"] = "tool_start"
    id: str
    name: str
    arguments: dict[str, Any]


class ToolEnd(_Event):
    type: Literal["tool_end"] = "tool_end"
    id: str
    ms: int
    is_error: bool
    text: str


class Text(_Event):
    type: Literal["text"] = "text"
    delta: str


class Done(_Event):
    type: Literal["done"] = "done"
    input_tokens: int
    output_tokens: int
    tool_calls: int


ErrorKind = Literal["model_busy", "timeout", "too_many_steps", "no_answer", "failed"]


class Error(_Event):
    type: Literal["error"] = "error"
    kind: ErrorKind
    message: str
    retry_after: int | None = None


Event = Annotated[ToolStart | ToolEnd | Text | Done | Error, Field(discriminator="type")]


def sse(event: ToolStart | ToolEnd | Text | Done | Error) -> bytes:
    """One event as a ``data:`` line and a blank line."""
    return b"data: " + event.model_dump_json(by_alias=True).encode() + b"\n\n"
