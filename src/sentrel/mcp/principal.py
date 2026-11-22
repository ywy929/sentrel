"""Who is calling an MCP tool, bound for the call.

A service key holding ``mcp:use``, or a user admitted by an assistant grant
(``sentrel.assistant.grant``), which the HTTP door tries after the key.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.errors import Unauthenticated
from sentrel.identity.deps import _service_principal
from sentrel.identity.principal import Principal
from sentrel.mcp.results import ToolError

MCP_SCOPE = "mcp:use"

_current: ContextVar[Principal] = ContextVar("sentrel_mcp_principal")


async def principal_from_key(db: AsyncSession, credential: str) -> Principal | None:
    """The principal ``credential`` names, if it is a live service key holding ``mcp:use``.

    Only service keys: a person's token can span tenants and is not issued for this door.
    """
    try:
        principal = await _service_principal(db, credential)
    except Unauthenticated:
        return None
    return principal if MCP_SCOPE in principal.scopes else None


@contextmanager
def bind_principal(principal: Principal) -> Iterator[None]:
    """Make ``principal`` the caller of every tool call made inside the block."""
    token = _current.set(principal)
    try:
        yield
    finally:
        _current.reset(token)


def bound_principal() -> Principal | None:
    return _current.get(None)


class ScopeDenied(ToolError):
    """The key lacks the scope the tool needs."""


def require_scope(principal: Principal, scope: str) -> None:
    if scope not in principal.scopes:
        raise ScopeDenied(
            f"This key lacks the {scope} scope that this tool needs; ask an administrator "
            "to grant it, or use a tool the key can already call."
        )
