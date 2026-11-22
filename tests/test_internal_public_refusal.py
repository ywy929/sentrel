"""``/internal/*`` never answers a request that came through the tunnel.

Cloudflare adds ``Cf-Connecting-Ip`` to every request it forwards; the platform's own callers
(EMQX, the forwarder, the scheduler) reach the API inside compose without it. A tunnelled
request to an internal path gets the API's plain 404, before routing or authentication.
"""

import logging
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from starlette.types import ASGIApp

from sentrel.main import create_app
from sentrel.settings import Settings
from tests.conftest import TEST_BROKER_AUTH_SECRET, TEST_SCHEDULER_SECRET


def _internal_routes(app: FastAPI) -> list[tuple[str, str]]:
    """Every registered operation under /internal. Routers are included lazily: flatten them."""
    return sorted(
        (method, route.path)
        for route in iter_route_contexts(app.routes)
        if route.path is not None and route.path.startswith("/internal") and route.methods
        for method in route.methods
    )


INTERNAL = _internal_routes(create_app(Settings(_env_file=None)))
TUNNEL = {"Cf-Connecting-Ip": "203.0.113.77"}
NOT_FOUND = {"error": {"code": "not_found", "message": "Not Found", "details": None}}


@pytest.fixture
def records() -> Iterator[list[logging.LogRecord]]:
    seen: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    handler = Capture()
    log = logging.getLogger("sentrel")
    log.addHandler(handler)
    yield seen
    log.removeHandler(handler)


def test_the_parametrised_routes_are_the_served_ones(app: ASGIApp) -> None:
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    assert _internal_routes(inner) == INTERNAL
    assert ("POST", "/internal/broker/authenticate") in INTERNAL
    assert len(INTERNAL) >= 7


@pytest.mark.parametrize(("method", "path"), INTERNAL)
async def test_internal_with_cf_header_404_for_every_internal_route(
    client: httpx.AsyncClient, records: list[logging.LogRecord], method: str, path: str
) -> None:
    # Even with the right secret: the header alone decides.
    headers = {**TUNNEL, "Authorization": f"Bearer {TEST_SCHEDULER_SECRET}"}
    r = await client.request(method, path, headers=headers, json={})
    assert r.status_code == 404
    assert r.json() == NOT_FOUND
    assert r.headers["x-request-id"]
    refusals = [rec for rec in records if rec.levelno == logging.WARNING]
    assert len(refusals) == 1
    assert path in refusals[0].getMessage()
    for rec in records:
        assert "203.0.113.77" not in rec.getMessage()
        assert "203.0.113.77" not in str(vars(rec))
    access = [rec for rec in records if rec.name == "sentrel.access"]
    assert len(access) == 1 and "-> 404" in access[0].getMessage()


async def test_refusal_logs_the_path_escaped_and_clipped(
    client: httpx.AsyncClient, records: list[logging.LogRecord]
) -> None:
    path = "/internal/x%0Afake%20line%1B[31m" + "y" * 400
    r = await client.post(path, headers=TUNNEL)
    assert r.status_code == 404
    [refusal] = [rec for rec in records if rec.levelno == logging.WARNING]
    message = refusal.getMessage()
    assert "\n" not in message and "\x1b" not in message
    assert "\\n" in message and "\\x1b" in message  # escaped, still readable
    logged = message.split(" ", 2)[2]
    assert len(logged) <= 200 + len(": arrived through the tunnel")
    [access] = [rec for rec in records if rec.name == "sentrel.access"]
    assert "\n" not in access.getMessage() and "\x1b" not in access.getMessage()


async def test_cf_header_case_and_empty_value_still_refused(client: httpx.AsyncClient) -> None:
    for headers in ({"CF-CONNECTING-IP": "203.0.113.77"}, {"cf-connecting-ip": ""}):
        r = await client.post("/internal/broker/authenticate", headers=headers, json={})
        assert r.status_code == 404 and r.json() == NOT_FOUND


@pytest.mark.parametrize(("method", "path"), INTERNAL)
async def test_internal_without_cf_header_still_authenticates(
    client: httpx.AsyncClient, method: str, path: str
) -> None:
    r = await client.request(method, path, json={})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthenticated"


async def test_public_paths_ignore_the_cf_header(client: httpx.AsyncClient) -> None:
    assert (await client.get("/healthz", headers=TUNNEL)).status_code == 200
    r = await client.get("/api/v1/sites", headers=TUNNEL)
    assert r.status_code == 401  # routed and authenticated as usual


async def test_broker_authenticate_answers_inside_compose(client: httpx.AsyncClient) -> None:
    """EMQX calls it with its own secret and no Cloudflare header: it still answers."""
    r = await client.post(
        "/internal/broker/authenticate",
        headers={"Authorization": f"Bearer {TEST_BROKER_AUTH_SECRET}"},
        json={"username": "nobody", "password": "x", "clientid": "nobody"},
    )
    assert r.status_code == 200 and r.json()["result"] == "deny"
