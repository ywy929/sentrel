"""The pooled engine takes its size from settings; the no-pool DDL engine is untouched."""

from collections.abc import Iterator

import pytest
from sqlalchemy.pool import NullPool

from sentrel.db import engine as db_engine
from sentrel.main import create_app
from sentrel.settings import Settings

URL = "postgresql+asyncpg://pool_user:pool_pw@localhost:1/pool_db"


@pytest.fixture(autouse=True)
def _isolated_engines(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(db_engine, "_engines", {})
    monkeypatch.setattr(db_engine, "_ddl_engines", {})
    monkeypatch.setattr(db_engine, "_current_url", None)
    yield


def test_pool_defaults() -> None:
    settings = Settings()
    assert (settings.database_pool_size, settings.database_max_overflow) == (5, 5)


def test_pool_settings_reach_engine() -> None:
    db_engine.configure(URL, pool_size=3, max_overflow=2)
    pool = db_engine.get_engine().pool
    assert pool.size() == 3  # type: ignore[attr-defined]
    assert pool._max_overflow == 2  # type: ignore[attr-defined]


def test_app_passes_its_settings_to_the_engine() -> None:
    create_app(Settings(database_url=URL, database_pool_size=7, database_max_overflow=1))
    pool = db_engine.get_engine().pool
    assert pool.size() == 7  # type: ignore[attr-defined]
    assert pool._max_overflow == 1  # type: ignore[attr-defined]


def test_ddl_engine_stays_unpooled() -> None:
    assert isinstance(db_engine.get_ddl_engine(URL).pool, NullPool)


def test_configured_engine_hides_parameters() -> None:
    """Bound values (passwords, tokens) never reach error messages or logs from the real
    engine; the test suite's own engines set this themselves, so only this pins it."""
    db_engine.configure(URL)
    assert db_engine.get_engine().sync_engine.hide_parameters is True
