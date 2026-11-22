"""The assistant grant: a short-lived JWT that admits one user, in one tenant, at the MCP door.

It carries ``aud="sentrel-mcp"``. User access tokens carry no audience and are decoded with
none, so PyJWT refuses a grant presented as a REST bearer; and the door refuses a user token,
which has no audience.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt

from sentrel.identity.principal import Principal
from sentrel.identity.tokens import ALGORITHM
from sentrel.mcp.principal import MCP_SCOPE
from sentrel.settings import Settings

AUDIENCE = "sentrel-mcp"
GRANT_READ_SCOPES = frozenset({"hierarchy:read", "telemetry:read", "alarms:read"})
_GRANTABLE = GRANT_READ_SCOPES | {MCP_SCOPE}


def issue_grant(principal: Principal, settings: Settings) -> str:
    """A grant for a tenant-bound user: their read scopes, plus ``mcp:use``."""
    if principal.kind != "user":
        raise ValueError("an assistant grant is issued only for a user")
    if principal.tenant_id is None:
        raise ValueError("an assistant grant needs a tenant")
    now = datetime.now(UTC)
    payload = {
        "aud": AUDIENCE,
        "sub": str(principal.id),
        "tid": str(principal.tenant_id),
        "scp": sorted((principal.scopes & GRANT_READ_SCOPES) | {MCP_SCOPE}),
        "iat": now,
        "exp": now + timedelta(seconds=settings.assistant_grant_seconds),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


def decode_grant(token: str, settings: Settings) -> Principal | None:
    """The principal a valid, unexpired grant names; ``None`` for anything else."""
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            options={"require": ["aud", "exp", "iat", "sub", "tid", "scp"]},
        )
        scp = payload["scp"]
        if not isinstance(scp, list) or not all(isinstance(s, str) for s in scp):
            return None
        scopes = frozenset(scp) & _GRANTABLE
        if MCP_SCOPE not in scopes:
            return None
        return Principal(
            kind="user",
            id=UUID(payload["sub"]),
            tenant_id=UUID(payload["tid"]),
            scopes=scopes,
            platform_admin=False,
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
        return None
