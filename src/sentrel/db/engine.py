"""The application's async engine, built lazily on first use.

Nothing here connects or reads the environment at import time. ``create_app`` calls
``configure`` with its settings; anything that runs before that (or without an app, such as
the CLI) falls back to ``Settings().database_url``. Engines are cached per URL.
"""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from sentrel.settings import Settings

_engines: dict[str, AsyncEngine] = {}
_current_url: str | None = None


def configure(database_url: str, engine: AsyncEngine | None = None) -> None:
    """Make ``database_url`` the URL that ``get_engine()`` serves.

    Pass ``engine`` to use a prebuilt engine for that URL (tests use a NullPool engine);
    otherwise one is built on first use.
    """
    global _current_url
    _current_url = database_url
    if engine is not None:
        _engines[database_url] = engine


def get_engine(database_url: str | None = None) -> AsyncEngine:
    """The engine for ``database_url``, or for the configured URL when omitted."""
    global _current_url
    if database_url is None:
        if _current_url is None:
            _current_url = Settings().database_url
        database_url = _current_url
    engine = _engines.get(database_url)
    if engine is None:
        engine = create_async_engine(database_url, pool_pre_ping=True)
        _engines[database_url] = engine
    return engine


async def dispose_engines() -> None:
    """Close every pooled connection and forget the engines (app shutdown)."""
    engines = list(_engines.values())
    _engines.clear()
    for engine in engines:
        await engine.dispose()
