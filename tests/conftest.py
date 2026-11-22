"""Shared fixtures.

One Postgres 16 container per test session. Its roles come from docker/postgres-init.sql
(the same script compose runs), migrations are applied as ``sentrel_owner``, and the app
code connects as ``sentrel_app`` (NOSUPERUSER NOBYPASSRLS), so row-level security is real.
"""

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from asyncpg.exceptions import DeadlockDetectedError, LockNotAvailableError
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.types import ASGIApp
from testcontainers.community.postgres import PostgresContainer
from typer.testing import CliRunner as TyperRunner
from typer.testing import Result

from sentrel.cli import app as cli_app
from sentrel.db import engine as db_engine
from sentrel.db.deps import SystemDb
from sentrel.identity.models import User
from sentrel.identity.tokens import issue_access_token
from sentrel.main import create_asgi_app
from sentrel.settings import Settings
from sentrel.telemetry import partitions
from sentrel.tenancy.models import Tenant
from tests.emqx import broker as broker  # noqa: F401  (session fixture, see tests/emqx.py)
from tests.factories import make_tenant, make_user
from tests.markers import unmarked_broker_items
from tests.mcp_helpers import running

if sys.platform == "win32":  # aiomqtt needs add_reader, which the Proactor loop lacks
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

ROOT = Path(__file__).resolve().parent.parent
# compose.yaml runs the same image (tests/test_compose_config.py keeps them in step).
PG_IMAGE = (
    "postgres:16.15-alpine@sha256:aa6cb33cf4c19c765cefcf48d96176258800870a9a1e930ad126200f9d825139"
)
SUPERUSER = "postgres"
OWNER = ("sentrel_owner", "sentrel_owner")
APP_ROLE = ("sentrel_app", "sentrel_app")
TEST_JWT_SECRET = "test-secret-0123456789-0123456789-0123456789"
TEST_FORWARDER_SECRET = "test-forwarder-secret-0123456789-abcdef"
TEST_BROKER_AUTH_SECRET = "test-broker-auth-secret-0123456789-abcd"
TEST_SCHEDULER_SECRET = "test-scheduler-secret-0123456789-abcde"
TEST_COMMANDER_SECRET = "test-commander-secret-0123456789-abcde"
TEST_BLOB_SIGNING_SECRET = "test-blob-signing-secret-0123456789-abc"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """A test that starts the broker must carry ``e2e`` so the fast pass never starts EMQX."""
    unmarked = unmarked_broker_items(items)
    if unmarked:
        raise pytest.UsageError(
            "tests using the broker fixture must be marked e2e: " + ", ".join(unmarked)
        )


def _clear_sentrel_env() -> None:
    for key in [k for k in os.environ if k.upper().startswith("SENTREL_")]:
        del os.environ[key]


# The one key a test may use: the live test calls the real model only when it is set.
LIVE_GEMINI_API_KEY = os.environ.get("SENTREL_GEMINI_API_KEY")

# Clear at import time too, so nothing collected later can see the developer's env.
_clear_sentrel_env()


@pytest.fixture(autouse=True)
def _caplog_sees_sentrel(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """caplog's handler sits on the root logger, and the ``sentrel`` tree does not propagate
    to it once logging is configured: hand the tree that handler too. Not propagating from
    the start keeps each record captured once, whichever test configured logging first."""
    log = logging.getLogger("sentrel")
    monkeypatch.setattr(log, "propagate", False)
    log.addHandler(caplog.handler)
    yield
    log.removeHandler(caplog.handler)


@pytest.fixture(autouse=True)
def _no_sentrel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [k for k in os.environ if k.upper().startswith("SENTREL_")]:
        monkeypatch.delenv(key)


class Database:
    def __init__(self, container: PostgresContainer) -> None:
        self.container = container
        self.host = container.get_container_host_ip()
        self.port = int(container.get_exposed_port(5432))

    def url(self, role: tuple[str, str], dbname: str = "sentrel") -> str:
        user, password = role
        return f"postgresql+asyncpg://{user}:{password}@{self.host}:{self.port}/{dbname}"

    def psql(self, sql: str, dbname: str = "postgres") -> None:
        result = self.container.exec(
            ["sh", "-c", f"psql -v ON_ERROR_STOP=1 -U {SUPERUSER} -d {dbname} <<'SQL'\n{sql}\nSQL"]
        )
        assert result.exit_code == 0, result.output.decode(errors="replace")


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = database_url
    return cfg


@pytest.fixture(scope="session")
def database() -> Iterator[Database]:
    container = PostgresContainer(
        PG_IMAGE, username=SUPERUSER, password=SUPERUSER, dbname="postgres", driver=None
    )
    with container:
        db = Database(container)
        db.psql((ROOT / "docker" / "postgres-init.sql").read_text())
        command.upgrade(alembic_config(db.url(OWNER)), "head")
        yield db


FRESH_DB = "sentrel_migrations"


@pytest.fixture
def alembic_cfg_fresh_db(database: Database) -> Iterator[tuple[Config, str]]:
    """An empty database owned by sentrel_owner, for migration round trips."""
    database.psql(
        f"drop database if exists {FRESH_DB};\n"
        f"create database {FRESH_DB} owner sentrel_owner;\n"
        f"grant connect on database {FRESH_DB} to sentrel_app;"
    )
    url = database.url(OWNER, FRESH_DB)
    yield alembic_config(url), url
    database.psql(f"drop database if exists {FRESH_DB} with (force);")


@pytest.fixture(scope="session")
def test_settings(database: Database) -> Settings:
    return Settings(
        _env_file=None,
        database_url=database.url(APP_ROLE),
        migration_database_url=database.url(OWNER),
        env="test",
        jwt_secret=TEST_JWT_SECRET,
        forwarder_secret=TEST_FORWARDER_SECRET,
        broker_auth_secret=TEST_BROKER_AUTH_SECRET,
        scheduler_secret=TEST_SCHEDULER_SECRET,
        commander_secret=TEST_COMMANDER_SECRET,
        blob_signing_secret=TEST_BLOB_SIGNING_SECRET,
        # Pinned, not left to the environment: no test reaches the real model or a remote MCP
        # server (the live test passes LIVE_GEMINI_API_KEY itself).
        gemini_api_key=None,
        assistant_mcp_url=None,
        assistant_enabled=True,
    )


@pytest.fixture(scope="session")
async def app_engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    """App-role engine (subject to RLS). NullPool: no connection outlives the test using it."""
    engine = create_async_engine(
        test_settings.database_url, poolclass=NullPool, hide_parameters=True
    )
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
async def owner_engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_settings.migration_database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _db(
    test_settings: Settings, app_engine: AsyncEngine, owner_engine: AsyncEngine
) -> AsyncIterator[None]:
    """Point the app's engine at the test database; empty every table after each test.

    Truncating a partitioned table empties its partitions too. The partition cache is cleared
    because tests drop partitions and migrate other databases.
    """
    db_engine.configure(test_settings.database_url, app_engine)
    partitions.reset_cache()
    yield
    partitions.reset_cache()
    await _truncate_all(owner_engine)


TRUNCATE_ATTEMPTS = 5


async def _truncate_all(owner_engine: AsyncEngine) -> None:
    """Empty every table. A push still in flight from the shared broker lane can hold a lock
    this TRUNCATE needs (ACCESS EXCLUSIVE), so give up on a lock quickly and try again."""
    async with owner_engine.connect() as conn:
        tables = (
            await conn.scalars(
                text(
                    "select quote_ident(tablename) from pg_tables "
                    "where schemaname = 'public' and tablename <> 'alembic_version'"
                )
            )
        ).all()
        await conn.execute(text("set lock_timeout = '2s'"))
        for attempt in range(TRUNCATE_ATTEMPTS):
            try:
                if tables:
                    await conn.execute(text(f"truncate {', '.join(tables)} cascade"))
                return
            except DBAPIError as exc:
                transient = (DeadlockDetectedError, LockNotAvailableError)
                cause = getattr(exc.orig, "__cause__", None)
                if attempt == TRUNCATE_ATTEMPTS - 1 or not isinstance(cause, transient):
                    raise
                await asyncio.sleep(0.5)


@pytest.fixture
async def owner_conn(owner_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Autocommit connection as the table owner, in system scope: sees every committed row.

    The tables FORCE row-level security, so even the owner needs a scope.
    """
    async with owner_engine.connect() as conn:
        await conn.execute(text("select set_config('app.scope', 'system', false)"))
        yield conn


@pytest.fixture
def app(test_settings: Settings) -> ASGIApp:
    asgi_app = create_asgi_app(test_settings)
    inner = asgi_app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)

    @inner.get("/_test/int")
    async def _int(n: int) -> dict[str, int]:
        return {"n": n}

    @inner.get("/_test/boom")
    async def _boom() -> None:
        raise RuntimeError("secret internal detail")

    @inner.post("/_test/tenants/{slug}")
    async def _create_tenant(slug: str, db: SystemDb) -> dict[str, str]:
        db.add(Tenant(slug=slug, name=slug.title()))
        await db.flush()
        return {"slug": slug}

    @inner.post("/_test/tenants/{slug}/boom")
    async def _create_tenant_then_fail(slug: str, db: SystemDb) -> None:
        db.add(Tenant(slug=slug, name=slug.title()))
        await db.flush()
        raise RuntimeError("after the insert")

    return asgi_app


@pytest.fixture
async def door(app: ASGIApp) -> AsyncIterator[ASGIApp]:
    async with running(app) as live:
        yield live


@pytest.fixture
async def client(app: ASGIApp) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def auth_headers(user: User, tenant: Tenant | None = None) -> dict[str, str]:
    """An ``Authorization`` header carrying a fresh token for ``user`` (in ``tenant``, if given).

    Signed with the test secret, so the ``app`` fixture accepts it.
    """
    settings = Settings(
        _env_file=None,
        env="test",
        jwt_secret=TEST_JWT_SECRET,
        forwarder_secret=TEST_FORWARDER_SECRET,
        broker_auth_secret=TEST_BROKER_AUTH_SECRET,
        scheduler_secret=TEST_SCHEDULER_SECRET,
        commander_secret=TEST_COMMANDER_SECRET,
        blob_signing_secret=TEST_BLOB_SIGNING_SECRET,
    )
    token, _ = issue_access_token(
        user_id=user.id, tenant_id=tenant.id if tenant is not None else None, settings=settings
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def tenant_b() -> Tenant:
    """The second tenant that ``client_b`` acts in."""
    return await make_tenant("borealis")


@pytest.fixture
async def client_b(app: ASGIApp, tenant_b: Tenant) -> AsyncIterator[httpx.AsyncClient]:
    """A client on the same app, signed in as an admin of the second tenant ("borealis")."""
    admin = await make_user("admin@borealis.example", tenant=tenant_b, role="admin")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=auth_headers(admin, tenant_b)
    ) as c:
        yield c


class CliRunner:
    """Runs the admin CLI against the test database, off the event loop.

    The CLI calls ``asyncio.run`` itself, so it must not run on the test's loop.
    """

    def __init__(self, settings: Settings, engine: AsyncEngine) -> None:
        self._settings = settings
        self._engine = engine

    async def invoke(self, args: list[str], input: str | None = None) -> Result:
        try:
            return await asyncio.to_thread(TyperRunner().invoke, cli_app, args, input)
        finally:
            # The CLI disposes the engine registry when it finishes; put the test engine back.
            db_engine.configure(self._settings.database_url, self._engine)


@pytest.fixture
def cli_runner(
    test_settings: Settings, app_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> CliRunner:
    """The CLI reads its settings from the environment, so point it at the container."""
    monkeypatch.setenv("SENTREL_DATABASE_URL", test_settings.database_url)
    monkeypatch.setenv("SENTREL_MIGRATION_DATABASE_URL", test_settings.migration_database_url)
    return CliRunner(test_settings, app_engine)
