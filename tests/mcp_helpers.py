"""Shared helpers for the MCP tests: the app lifespan, a client session, a reply's text."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from starlette.types import ASGIApp

BASE = "http://test"


@asynccontextmanager
async def running(asgi_app: ASGIApp) -> AsyncIterator[ASGIApp]:
    """Run the app's lifespan: the MCP session manager only serves inside it.

    The ``app`` fixture does not run it (ASGITransport never sends lifespan events). The
    session manager holds an anyio task group, which must be entered and left in one task,
    and an async fixture's setup and teardown run in different tasks: so the lifespan runs
    in a task of its own.
    """
    inner = asgi_app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    started, stop = asyncio.Event(), asyncio.Event()

    async def serve() -> None:
        async with inner.router.lifespan_context(inner):
            started.set()
            await stop.wait()

    task = asyncio.create_task(serve())
    ready = asyncio.create_task(started.wait())
    await asyncio.wait({task, ready}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        ready.cancel()
        task.result()  # startup failed: raise its error
    try:
        yield asgi_app
    finally:
        stop.set()
        await task


@asynccontextmanager
async def mcp_session(asgi_app: ASGIApp, key: str) -> AsyncIterator[ClientSession]:
    transport = httpx.ASGITransport(app=asgi_app)
    headers = {"Authorization": f"Bearer {key}"}
    async with (
        httpx.AsyncClient(transport=transport, base_url=BASE, headers=headers) as client,
        streamable_http_client(f"{BASE}/mcp", http_client=client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


def text_of(result: Any) -> str:
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text
