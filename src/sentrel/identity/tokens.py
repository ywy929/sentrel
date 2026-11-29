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
    expires_at: datetime | None = None


def issue_access_token(
    *,
    user_id: UUID,
    tenant_id: UUID | None,
    settings: Settings,
    expires_at: datetime | None = None,
) -> tuple[str, int]:
    """Return ``(token, seconds until expiry)``. The role is deliberately not a claim.

    ``expires_at`` keeps an earlier token's expiry (a tenant switch is not a refresh)."""
    now = datetime.now(UTC)
    exp = expires_at or now + timedelta(seconds=settings.access_token_minutes * 60)
    expires_in = max(0, int((exp - now).total_seconds()))
    payload = {
        "sub": str(user_id),
        "tid": str(tenant_id) if tenant_id is not None else None,
        "iat": now,
        "exp": exp,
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
            user_id=UUID(payload["sub"]),
            tenant_id=UUID(tid) if tid is not None else None,
            expires_at=datetime.fromtimestamp(int(payload["exp"]), UTC),
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
        raise Unauthenticated() from None
