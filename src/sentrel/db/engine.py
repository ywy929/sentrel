"""The application's async engine, built lazily on first use.

Nothing here connects or reads the environment at import time. ``create_app`` calls
``configure`` with its settings; anything that runs before that (or without an app, such as
the CLI) falls back to ``Settings().database_url``. Engines are cached per URL.

``get_ddl_engine`` serves a second engine for the same URL with no pool, for short
statements that must not compete with requests for pooled connections (partition DDL).
"""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from sentrel.settings import Settings

_engines: dict[str, AsyncEngine] = {}
_ddl_engines: dict[str, AsyncEngine] = {}
_current_url: str | None = None
_pool_size: int | None = None
_max_overflow: int | None = None


def configure(
    database_url: str,
    engine: AsyncEngine | None = None,
    *,
    pool_size: int | None = None,
    max_overflow: int | None = None,
) -> None:
    """Make ``database_url`` the URL that ``get_engine()`` serves.

    Pass ``engine`` to use a prebuilt engine for that URL (tests use a NullPool engine);
    otherwise one is built on first use, sized by ``pool_size`` and ``max_overflow`` (the
    ``Settings`` values when omitted).
    """
    global _current_url, _pool_size, _max_overflow
    _current_url = database_url
    _pool_size = pool_size
    _max_overflow = max_overflow
    if engine is not None:
        _engines[database_url] = engine


def _resolve(database_url: str | None) -> str:
    global _current_url
    if database_url is None:
        if _current_url is None:
            _current_url = Settings().database_url
        database_url = _current_url
    return database_url


def get_engine(database_url: str | None = None) -> AsyncEngine:
    """The engine for ``database_url``, or for the configured URL when omitted."""
    database_url = _resolve(database_url)
    engine = _engines.get(database_url)
    if engine is None:
        settings = Settings()
        engine = create_async_engine(
            database_url,
            pool_pre_ping=True,
            hide_parameters=True,
            pool_size=_pool_size if _pool_size is not None else settings.database_pool_size,
            max_overflow=(
                _max_overflow if _max_overflow is not None else settings.database_max_overflow
            ),
        )
        _engines[database_url] = engine
    return engine


def get_ddl_engine(database_url: str | None = None) -> AsyncEngine:
    """A ``NullPool`` engine for ``database_url`` (default: the configured URL).

    A caller that already holds a pooled connection can open one of these without waiting on
    the pool: each use opens its own connection and closes it at once.
    """
    database_url = _resolve(database_url)
    engine = _ddl_engines.get(database_url)
    if engine is None:
        engine = create_async_engine(database_url, poolclass=NullPool)
        _ddl_engines[database_url] = engine
    return engine


async def dispose_engines() -> None:
    """Close every pooled connection and forget the engines (app shutdown)."""
    engines = [*_engines.values(), *_ddl_engines.values()]
    _engines.clear()
    _ddl_engines.clear()
    for engine in engines:
        await engine.dispose()
