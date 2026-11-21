"""What a tool returns, and how it is rendered.

A tool returns one ``ToolResult``: a text block for the model and a model of the same facts
for structured content. A ``ToolError`` is one plain sentence saying what to do next; it is
rendered as an error result, never raised to the client.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, TypeAdapter

# Whitespace (Unicode line and paragraph separators included) and C0/C1 control characters.
_FLATTEN = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")
# Invisible format characters: zero-width, bidi embeddings, overrides and isolates, the byte
# order mark, the Mongolian vowel separator. Removed, so they cannot hide or reorder text.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\u180e]")
_ELLIPSIS = "…"


_STAMP: TypeAdapter[datetime] = TypeAdapter(datetime)


@dataclass(frozen=True)
class ToolResult:
    text: str
    data: BaseModel


class ToolError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + _ELLIPSIS


def clip_line(s: str, n: int = 120) -> str:
    """Untrusted text for the text block: one line, at most ``n`` characters."""
    return _clip(_FLATTEN.sub(" ", _INVISIBLE.sub("", s)).strip(), n)


def clip_block(s: str, n: int = 500) -> str:
    """Untrusted text for structured content: at most ``n`` characters."""
    return _clip(s, n)


def server_now() -> datetime:
    return datetime.now(UTC)


def stamp(value: datetime) -> str:
    """A time as structured content writes it, so the text block shows the same string."""
    return str(_STAMP.dump_python(value, mode="json"))


def and_more(lines: list[str], more: int) -> str:
    """The text block of a list: its lines, ending ``and N more`` when the list was capped."""
    return "\n".join([*lines, f"and {more} more"] if more else lines)


def render(result: ToolResult | ToolError) -> CallToolResult:
    if isinstance(result, ToolError):
        return CallToolResult(content=[TextContent(type="text", text=result.message)], isError=True)
    return CallToolResult(
        content=[TextContent(type="text", text=result.text)],
        structuredContent=result.data.model_dump(mode="json", by_alias=True),
        isError=False,
    )
