from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp

from sentrel.main import RequestIdMiddleware, create_app


@pytest.fixture
def app() -> ASGIApp:
    fastapi_app: FastAPI = create_app()

    @fastapi_app.get("/_test/int")
    async def _int(n: int) -> dict[str, int]:
        return {"n": n}

    @fastapi_app.get("/_test/boom")
    async def _boom() -> None:
        raise RuntimeError("secret internal detail")

    return RequestIdMiddleware(fastapi_app)


@pytest.fixture
async def client(app: ASGIApp) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
