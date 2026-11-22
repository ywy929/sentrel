"""The MCP stdio door: one service key, resolved once, bound for the whole session.

Stdout carries the protocol, so every log line goes to stderr. Rate limiting belongs to the
HTTP door and does not apply here: one process serves one client.
"""

from sentrel.db import engine as db_engine
from sentrel.db.session import system_session
from sentrel.mcp.principal import bind_principal, principal_from_key
from sentrel.mcp.server import build_server
from sentrel.settings import Settings


async def run_stdio(settings: Settings, service_key: str) -> bool:
    """Serve MCP on stdin/stdout as the key's principal until the client closes the stream.

    Returns False, having served nothing, when the key is not a live service key holding
    ``mcp:use``.
    """
    db_engine.configure(settings.database_url)
    try:
        async with system_session() as db:
            principal = await principal_from_key(db, service_key)
        if principal is None:
            return False
        server = build_server()
        with bind_principal(principal):
            await server.run_stdio_async()
        return True
    finally:
        await db_engine.dispose_engines()
