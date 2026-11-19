"""Gateway broker secrets: ``gk_`` plus 43 url-safe characters (256 bits).

Only the sha256 of the secret is stored; with that much randomness a fast hash is enough.
"""

import hashlib
import hmac
import secrets

SECRET_MARKER = "gk_"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# Compared against when a gateway has no secret, so that case costs the same as a wrong one.
_NO_SECRET_HASH = _hash(SECRET_MARKER + "0" * 43)


def issue_secret() -> tuple[str, str]:
    """Return ``(secret, sha256 hex of the secret)``."""
    secret = SECRET_MARKER + secrets.token_urlsafe(32)
    return secret, _hash(secret)


def secret_matches(secret: str, stored: str | None) -> bool:
    """Constant-time comparison; ``stored=None`` (no secret issued) compares against a dummy
    and is always ``False``."""
    expected = stored if stored is not None else _NO_SECRET_HASH
    matched = hmac.compare_digest(_hash(secret), expected)
    return matched and stored is not None
