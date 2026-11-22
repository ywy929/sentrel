"""The MCP HTTP door: stateless streamable HTTP at ``/mcp``, behind three checks.

1. Origin: a request carrying an ``Origin`` header not in ``mcp_allowed_origins`` is ``403``.
2. Auth: a live service key holding ``mcp:use``, or else a valid assistant grant; anything
   else is ``401`` with a ``WWW-Authenticate: Bearer`` challenge (there is no OAuth
   discovery). A person's access token is refused.
3. Rate: 120 requests a minute per principal, counted in Postgres; over it is ``429`` with
   ``Retry-After``. Every authenticated request counts (``tools/list`` included); Origin and
   auth refusals do not. The wait never outlasts the minute.

The admitted principal is bound for the request, so the tools see it.
"""

from datetime import UTC, datetime

from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from sentrel import ratelimit
from sentrel.db.session import system_session, tenant_session
from sentrel.errors import AppError, Forbidden, TooManyRequests, Unauthenticated
from sentrel.identity.deps import bearer_credential
from sentrel.identity.principal import Principal
from sentrel.logging_json import note_principal
from sentrel.mcp.grant import decode_grant
from sentrel.mcp.principal import bind_principal, principal_from_key
from sentrel.settings import Settings

RATE_LIMIT = 120
RATE_PURPOSE = "mcp"


def _refusal(error: AppError) -> JSONResponse:
    headers = dict(error.headers or {})
    if isinstance(error, Unauthenticated):
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        status_code=error.status,
        content={"error": {"code": error.code, "message": error.message, "details": None}},
        headers=headers,
    )


class McpDoor:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings
        self.allowed_origins = frozenset(settings.mcp_allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            principal = await self._admit(Request(scope))
        except AppError as error:
            await _refusal(error)(scope, receive, send)
            return
        note_principal(principal.kind, principal.id)
        with bind_principal(principal):
            await self.app(scope, receive, send)

    async def _admit(self, request: Request) -> Principal:
        origin = request.headers.get("origin")
        if origin is not None and origin not in self.allowed_origins:
            raise Forbidden("This origin may not call the MCP endpoint")
        credential = bearer_credential(request)
        async with system_session() as db:
            principal = await principal_from_key(db, credential)
        if principal is None:
            principal = decode_grant(credential, self.settings)
        if principal is None or principal.tenant_id is None:
            raise Unauthenticated()
        async with tenant_session(principal.tenant_id) as db:
            wait = await ratelimit.take(
                db,
                principal.tenant_id,
                principal.id,
                RATE_PURPOSE,
                datetime.now(UTC),
                limit=RATE_LIMIT,
            )
        if wait is not None:
            raise TooManyRequests("Too many MCP requests; wait and try again", wait)
        return principal
