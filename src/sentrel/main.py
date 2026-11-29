import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, cast

import httpx
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sentrel.alarms.routes import router as alarms_router
from sentrel.alarms.routes_internal import router as alarm_sweep_router
from sentrel.assistant.gemini import gemini_factory
from sentrel.assistant.routes import router as assistant_router
from sentrel.blobs.local import router as blob_local_router
from sentrel.blobs.routes import router as uploads_router
from sentrel.blobs.store import store_from_settings
from sentrel.broker.routes_auth import router as broker_auth_router
from sentrel.broker.routes_push import router as broker_push_router
from sentrel.catalogue.routes_cadence import router as cadence_router
from sentrel.catalogue.routes_device_types import router as device_types_router
from sentrel.changes.routes import router as changes_router
from sentrel.control.dispatch import (
    COMMAND_TIMEOUT_S,
    BrokerSender,
    Senders,
    VendorSender,
    command_http,
)
from sentrel.control.profiles import profiles_router, schedules_router
from sentrel.control.routes import router as control_router
from sentrel.control.routes_commands import router as commands_router
from sentrel.control.routes_internal import router as control_tick_router
from sentrel.db import engine as db_engine
from sentrel.devices.routes_devices import router as devices_router
from sentrel.devices.routes_gateways import router as gateways_router
from sentrel.errors import UNAUTHENTICATED_MESSAGE, VALIDATION_MESSAGE, AppError
from sentrel.events.routes import router as events_router
from sentrel.hierarchy.routes_sites import router as sites_router
from sentrel.hierarchy.routes_status import router as site_status_router
from sentrel.hierarchy.routes_zones import router as zones_router
from sentrel.identity.routes_auth import router as auth_router
from sentrel.identity.routes_members import router as members_router
from sentrel.identity.routes_principals import router as principals_router
from sentrel.internal.routes_maintenance import router as maintenance_router
from sentrel.logging_json import configure_logging, request_context
from sentrel.mcp.http import McpDoor
from sentrel.mcp.server import build_server
from sentrel.settings import Settings
from sentrel.telemetry import partitions
from sentrel.telemetry.routes_aggregate import router as site_aggregate_router
from sentrel.telemetry.routes_ingest import router as ingest_router
from sentrel.telemetry.routes_read import bulk_router as telemetry_router
from sentrel.telemetry.routes_read import device_router as telemetry_device_router
from sentrel.telemetry.routes_receptions import router as receptions_router
from sentrel.tenancy.routes_tenants import router as tenants_router
from sentrel.vendors import chillnet, polarbase  # noqa: F401  (adapters register on import)
from sentrel.vendors.routes import router as vendors_router
from sentrel.vendors.routes_internal import router as vendor_pull_router

logger = logging.getLogger("sentrel.access")
error_logger = logging.getLogger("sentrel.error")
refusal_logger = logging.getLogger("sentrel.internal")


def _escaped(text: str) -> str:
    """``text`` with control characters escaped (``repr`` style), so it stays on one line."""
    return repr(text)[1:-1]


def _loggable_path(path: str) -> str:
    """The request path for the access log, escaped; a local blob URL's path is its bearer
    token."""
    return "/blobs/<token>" if path.startswith("/blobs/") else _escaped(path)


_HTTP_CODES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "validation_error",
}


def _encodable(value: Any) -> Any:
    """``value`` with every string made UTF-8 encodable (an unpaired surrogate becomes its
    ``\\udXXX`` escape), so echoed request input can never turn an error body into a 500."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {_encodable(k): _encodable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_encodable(v) for v in value]
    return value


def _envelope(
    status: int, code: str, message: str, details: Any = None, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=_encodable({"error": {"code": code, "message": message, "details": details}}),
        headers=headers,
    )


# Each handler is registered for one exception class only, so the cast holds.
async def _app_error(_: Request, raised: Exception) -> JSONResponse:
    exc = cast(AppError, raised)
    return _envelope(exc.status, exc.code, exc.message, exc.details, exc.headers)


async def _validation_error(_: Request, raised: Exception) -> JSONResponse:
    exc = cast(RequestValidationError, raised)
    # `input` and `url` are dropped: `input` would echo the request body, passwords included.
    errors = [{k: v for k, v in e.items() if k not in ("input", "url")} for e in exc.errors()]
    return _envelope(
        422,
        "validation_error",
        VALIDATION_MESSAGE,
        {"errors": jsonable_encoder(errors, custom_encoder={Exception: str})},
    )


async def _http_error(_: Request, raised: Exception) -> JSONResponse:
    exc = cast(StarletteHTTPException, raised)
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    headers = dict(exc.headers) if exc.headers else None
    message = UNAUTHENTICATED_MESSAGE if exc.status_code == 401 else str(exc.detail)
    return _envelope(exc.status_code, code, message, None, headers)


MAX_LOGGED_PATH = 200


class InternalRefusalMiddleware:
    """Refuse ``/internal/*`` to anything that came through the Cloudflare tunnel.

    Cloudflare adds ``Cf-Connecting-Ip`` to every request it forwards, and the platform's own
    callers never send it, so its presence (any value) means the request is from outside. The
    answer is the API's plain 404, before routing or authentication: a second line behind
    whatever routes outside traffic in, holding even if that ever forwards an internal path.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["path"].startswith("/internal/")
            and any(name == b"cf-connecting-ip" for name, _ in scope["headers"])
        ):
            # The header's value (a client address) is not logged; the path is the caller's.
            refusal_logger.warning(
                "refused %s %s: arrived through the tunnel",
                scope["method"],
                _escaped(scope["path"])[:MAX_LOGGED_PATH],
            )
            await _envelope(404, "not_found", "Not Found")(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
    error_logger.error("unhandled exception", exc_info=exc)
    return _envelope(500, "internal_error", "Internal error")


WARM_UP_TIMEOUT_S = 10


async def _warm_partitions() -> None:
    """Ensure this month's and next month's partitions of each partitioned table, so ingest
    and the reception log find them cached.

    Never fatal: the database may not be up yet, and ``/healthz`` must still answer. Writers
    ensure any missing month on demand. Each table is tried on its own.
    """
    months = partitions.current_and_next_month(datetime.now(UTC).date())
    tables: tuple[partitions.PartitionedTable, ...] = ("telemetry", "receptions")
    for table in tables:
        try:
            await asyncio.wait_for(partitions.ensure_months(months, table), WARM_UP_TIMEOUT_S)
        except Exception:
            error_logger.error("%s partition warm-up failed", table, exc_info=True)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    await _warm_partitions()
    # The one place the command senders are built; the command routes read them from here.
    # The MCP door serves only while its session manager runs.
    async with (
        httpx.AsyncClient(timeout=COMMAND_TIMEOUT_S) as client,
        app.state.mcp_server.session_manager.run(),
    ):
        settings: Settings = app.state.settings
        app.state.senders = Senders(
            broker=BrokerSender(settings.broker_url, settings.commander_secret),
            vendor=VendorSender(command_http(client)),
        )
        app.state.blob_store = store_from_settings(settings)
        yield
    await db_engine.dispose_engines()


def _package_version() -> str:
    """The installed package's version; a source tree run without installing it has none."""
    try:
        return version("sentrel")
    except PackageNotFoundError:
        return "0.0.0+unknown"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()
    app = FastAPI(
        title="sentrel",
        version=_package_version(),
        docs_url="/api/v1/docs",
        openapi_url="/api/v1/openapi.json",
        lifespan=_lifespan,
    )
    app.state.settings = settings
    # The assistant's model; tests replace it. No key means none, and the assistant is off.
    app.state.model_factory = gemini_factory(settings) if settings.gemini_api_key else None
    # Records the URL only; the engine is built on first use.
    db_engine.configure(
        settings.database_url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
    )

    app.add_exception_handler(AppError, _app_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unhandled)
    app.add_middleware(InternalRefusalMiddleware)

    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(principals_router, prefix="/api/v1")
    app.include_router(members_router, prefix="/api/v1")
    app.include_router(tenants_router, prefix="/api/v1")
    app.include_router(sites_router, prefix="/api/v1")
    app.include_router(site_status_router, prefix="/api/v1")
    app.include_router(site_aggregate_router, prefix="/api/v1")
    app.include_router(control_router, prefix="/api/v1")
    app.include_router(commands_router, prefix="/api/v1")
    app.include_router(profiles_router, prefix="/api/v1")
    app.include_router(schedules_router, prefix="/api/v1")
    app.include_router(zones_router, prefix="/api/v1")
    app.include_router(device_types_router, prefix="/api/v1")
    app.include_router(cadence_router, prefix="/api/v1")
    app.include_router(gateways_router, prefix="/api/v1")
    app.include_router(devices_router, prefix="/api/v1")
    app.include_router(changes_router, prefix="/api/v1")
    app.include_router(ingest_router, prefix="/api/v1")
    app.include_router(telemetry_device_router, prefix="/api/v1")
    app.include_router(telemetry_router, prefix="/api/v1")
    app.include_router(receptions_router, prefix="/api/v1")
    app.include_router(alarms_router, prefix="/api/v1")
    app.include_router(vendors_router, prefix="/api/v1")
    app.include_router(uploads_router, prefix="/api/v1")
    app.include_router(events_router, prefix="/api/v1")
    app.include_router(assistant_router, prefix="/api/v1")

    app.include_router(broker_auth_router)
    app.include_router(broker_push_router)
    app.include_router(maintenance_router)
    app.include_router(alarm_sweep_router)
    app.include_router(vendor_pull_router)
    app.include_router(control_tick_router)
    if settings.blob_store == "local":
        app.include_router(blob_local_router)

    # A route for exactly /mcp, not a mount: every other path still gets the API's own 404.
    mcp_server = build_server()
    app.state.mcp_server = mcp_server
    door = McpDoor(mcp_server.streamable_http_app(), settings)
    app.router.routes.append(Route("/mcp", door))

    # The built UI lives under /app only, so REST 404s outside it stay the API's own.
    ui_dist = Path(settings.ui_dist_dir)
    if (ui_dist / "index.html").is_file():
        app.mount("/app", StaticFiles(directory=ui_dist, html=True), name="ui")

    @app.get("/healthz", summary="Report that the process is up")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", response_model=None, summary="Report whether the database answers")
    async def readyz() -> dict[str, str] | JSONResponse:
        try:
            async with db_engine.get_engine(settings.database_url).connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            logger.warning("readiness check failed", exc_info=True)
            return _envelope(503, "not_ready", "Database unavailable")
        return {"status": "ok"}

    return app


class RequestIdMiddleware:
    """Plain ASGI wrapper: request ID on every response (even a 500) and one access-log line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = ""
        for name, value in scope["headers"]:
            if name == b"x-request-id":
                request_id = value.decode("latin-1").strip()[:128]
                break
        request_id = request_id or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id

        status = 500
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k, v) for k, v in message["headers"] if k.lower() != b"x-request-id"]
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        with request_context(request_id) as context:
            try:
                await self.app(scope, receive, send_with_id)
            finally:
                path = _loggable_path(scope["path"])
                duration_ms = round((time.perf_counter() - started) * 1000, 1)
                principal = context.principal or "-"
                logger.info(
                    "%s %s -> %d (%.1f ms) request_id=%s principal=%s",
                    scope["method"],
                    path,
                    status,
                    duration_ms,
                    request_id,
                    principal,
                    extra={
                        "method": scope["method"],
                        "path": path,
                        "status": status,
                        "duration_ms": duration_ms,
                        "principal": principal,
                    },
                )


def create_asgi_app(settings: Settings | None = None) -> ASGIApp:
    """The API as served: logging configured, the request id middleware outermost."""
    settings = settings if settings is not None else Settings()
    configure_logging(settings)
    return RequestIdMiddleware(create_app(settings))
