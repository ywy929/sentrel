from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt

from sentrel.errors import Unauthenticated
from sentrel.settings import Settings

ALGORITHM = "HS256"


@dataclass(frozen=True)
class TokenClaims:
    user_id: UUID
    tenant_id: UUID | None


def issue_access_token(
    *, user_id: UUID, tenant_id: UUID | None, settings: Settings
) -> tuple[str, int]:
    """Return ``(token, seconds until expiry)``. The role is deliberately not a claim."""
    expires_in = settings.access_token_minutes * 60
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "tid": str(tenant_id) if tenant_id is not None else None,
        "iat": now,
        "exp": now + timedelta(seconds=expires_in),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM), expires_in


def decode_access_token(token: str, settings: Settings) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "iat", "sub"]},
        )
        tid = payload.get("tid")
        return TokenClaims(
            user_id=UUID(payload["sub"]), tenant_id=UUID(tid) if tid is not None else None
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
        raise Unauthenticated() from None
