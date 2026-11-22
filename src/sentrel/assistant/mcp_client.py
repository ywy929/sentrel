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


class McpSessionLost(Exception):
    """The MCP session ended under the caller: a refused or failed HTTP exchange."""

    def __init__(self, status: int | None) -> None:
        super().__init__(f"MCP session lost (status {status})")
        self.status = status


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    structured: dict[str, Any] | None
    is_error: bool


_HTTP_FAILURES = (httpx.HTTPStatusError, httpx.TransportError)


def _http_failure(error: BaseException) -> httpx.HTTPError | None:
    """The first refused or failed HTTP exchange inside ``error``, however deeply grouped."""
    if isinstance(error, _HTTP_FAILURES):
        return error
    if isinstance(error, BaseExceptionGroup):
        for inner in error.exceptions:
            found = _http_failure(inner)
            if found is not None:
                return found
    return None


class McpTools:
    """The tools the grant reaches, and a call for one of them.

    Per-call failures come back as error outcomes: an unknown name, a protocol error, a
    result that fails its output schema, and the server's own error results. Losing the
    session (the door refusing a request, a 5xx, a timeout) is not per call: the transport
    tears the session down and ``open_tools`` raises ``McpSessionLost``.
    """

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
        except McpError as error:
            return ToolOutcome(
                text=f"The {name} call failed: {clip_line(error.error.message, 200)}",
                structured=None,
                is_error=True,
            )
        except RuntimeError:
            # The client refuses structured content that fails the tool's output schema.
            return ToolOutcome(
                text=f"The {name} result was malformed on the server; try another tool.",
                structured=None,
                is_error=True,
            )
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        return ToolOutcome(text=text, structured=result.structuredContent, is_error=result.isError)


@asynccontextmanager
async def open_tools(
    grant: str, settings: Settings, app: ASGIApp | None
) -> AsyncIterator[McpTools]:
    """One MCP session for one question; closed when the block ends.

    Raises ``McpSessionLost`` (with the HTTP status, if there was one) when an HTTP exchange
    is refused or fails mid-session.
    """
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
    try:
        async with (
            client,
            streamable_http_client(url, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = (await session.list_tools()).tools
            yield McpTools(session, tools)
    except (*_HTTP_FAILURES, BaseExceptionGroup) as error:
        failure = _http_failure(error)
        if failure is None:
            raise
        status = (
            failure.response.status_code if isinstance(failure, httpx.HTTPStatusError) else None
        )
        raise McpSessionLost(status) from failure
