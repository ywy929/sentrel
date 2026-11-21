"""What every MCP tool is made of, and the parts tools share.

A tool is a ``ToolSpec``: its name, the scope it needs, a description written to
``describe``'s template, its output model and its handler. The handler is
``async (db, principal, **arguments) -> ToolResult``; ``db`` is a session in the caller's
tenant, opened by the server's call wrapper. Parameters after ``db`` and ``principal`` are the
tool's arguments: annotate each with a ``Field`` description saying where its value comes from.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel

from sentrel.mcp.results import ToolResult
from sentrel.pagination import DEFAULT_LIMIT, MAX_LIMIT
from sentrel.schemas import CamelModel

__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "ListOut", "ToolOut", "ToolSpec", "describe"]

Handler = Callable[..., Awaitable[ToolResult]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    scope: str
    description: str
    output: type[BaseModel]
    handler: Handler


def describe(*, use: str, returns: str, cap: str, then: str) -> str:
    """A tool description: when to use it, what it returns, its cap, which tool comes next."""
    return " ".join((use, returns, cap, then))


class ToolOut(CamelModel):
    server_now: datetime


class ListOut(ToolOut):
    """A capped list: ``more`` items follow this page, ``total`` match in all."""

    total: int
    more: int
    next_cursor: str | None
