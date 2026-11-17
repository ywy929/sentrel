"""Shared fixtures.

One Postgres 16 container per test session. Its roles come from docker/postgres-init.sql
(the same script compose runs), migrations are applied as ``sentrel_owner``, and the app
code connects as ``sentrel_app`` (NOSUPERUSER NOBYPASSRLS), so row-level security is real.
"""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.types import ASGIApp
from testcontainers.community.postgres import PostgresContainer

from sentrel.db import engine as db_engine
from sentrel.db.deps import SystemDb
from sentrel.main import create_asgi_app
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant

ROOT = Path(__file__).resolve().parent.parent
PG_IMAGE = "postgres:16-alpine"
SUPERUSER = "postgres"
OWNER = ("sentrel_owner", "sentrel_owner")
APP_ROLE = ("sentrel_app", "sentrel_app")


def _clear_sentrel_env() -> None:
    for key in [k for k in os.environ if k.upper().startswith("SENTREL_")]:
        del os.environ[key]


# Clear at import time too, so nothing collected later can see the developer's env.
_clear_sentrel_env()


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


@pytest.fixture(scope="session")
def test_settings(database: Database) -> Settings:
    return Settings(
        _env_file=None,
        database_url=database.url(APP_ROLE),
        migration_database_url=database.url(OWNER),
        env="test",
        jwt_secret="test-secret-0123456789-0123456789-0123456789",
    )


@pytest.fixture(scope="session")
async def app_engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    """App-role engine (subject to RLS). NullPool: no connection outlives the test using it."""
    engine = create_async_engine(test_settings.database_url, poolclass=NullPool)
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
    """Point the app's engine at the test database, and empty every table after each test."""
    db_engine.configure(test_settings.database_url, app_engine)
    yield
    async with owner_engine.connect() as conn:
        tables = (
            await conn.scalars(
                text(
                    "select quote_ident(tablename) from pg_tables "
                    "where schemaname = 'public' and tablename <> 'alembic_version'"
                )
            )
        ).all()
        if tables:
            await conn.execute(text(f"truncate {', '.join(tables)} cascade"))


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
async def client(app: ASGIApp) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
