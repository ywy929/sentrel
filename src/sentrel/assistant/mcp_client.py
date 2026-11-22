"""The assistant's MCP client: one real MCP session to ``/mcp``, authenticated by a grant.

With ``assistant_mcp_url`` unset the session runs in process, over httpx's ASGI transport to
the app's own ``/mcp`` route: the full protocol and the same door, with no network hop. The
app's lifespan must be running, as it is whenever the app serves requests.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import TextContent, Tool
from starlette.types import ASGIApp

from sentrel.mcp.results import clip_line
from sentrel.settings import Settings

IN_PROCESS_URL = "http://sentrel.internal/mcp"
TIMEOUT_S = 30.0


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    structured: dict[str, Any] | None
    is_error: bool


class McpTools:
    """The tools the grant reaches, and a call that never raises for a bad name or reply."""

    def __init__(self, session: ClientSession, tools: list[Tool]) -> None:
        self._session = session
        self.tools = tools

    def _no_such_tool(self, name: str) -> ToolOutcome:
        names = ", ".join(tool.name for tool in self.tools) or "none"
        return ToolOutcome(
            text=f"No tool named {clip_line(name, 60)}; use one of: {names}",
            structured=None,
            is_error=True,
        )

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name not in {tool.name for tool in self.tools}:
            return self._no_such_tool(name)
        try:
            result = await self._session.call_tool(name, arguments)
        except McpError:
            return ToolOutcome(
                text=f"The {name} call failed in the MCP protocol; try again or use another tool.",
                structured=None,
                is_error=True,
            )
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        return ToolOutcome(text=text, structured=result.structuredContent, is_error=result.isError)


@asynccontextmanager
async def open_tools(
    grant: str, settings: Settings, app: ASGIApp | None
) -> AsyncIterator[McpTools]:
    """One MCP session for one question; closed when the block ends."""
    headers = {"Authorization": f"Bearer {grant}"}
    if settings.assistant_mcp_url is None:
        if app is None:
            raise ValueError("the in-process MCP session needs the app")
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), headers=headers, timeout=TIMEOUT_S
        )
        url = IN_PROCESS_URL
    else:
        client = httpx.AsyncClient(headers=headers, timeout=TIMEOUT_S)
        url = settings.assistant_mcp_url
    async with (
        client,
        streamable_http_client(url, http_client=client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = (await session.list_tools()).tools
        yield McpTools(session, tools)
