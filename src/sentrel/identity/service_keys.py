"""Service keys: ``sk_<8 hex>_<43 url-safe chars>``.

The ``sk_<8 hex>`` part is the prefix, stored as a unique lookup handle. Only the sha256 of the
full key is stored; a key has 256 bits of randomness, so a fast hash is enough.
"""

import hashlib
import hmac
import re
import secrets

KEY_MARKER = "sk_"
_KEY_PATTERN = re.compile(r"sk_[0-9a-f]{8}_[A-Za-z0-9_-]{43}")
_PREFIX_LENGTH = len("sk_") + 8


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def generate_key() -> tuple[str, str, str]:
    """Return ``(full key, prefix, sha256 hex of the full key)``."""
    prefix = KEY_MARKER + secrets.token_hex(4)
    key = f"{prefix}_{secrets.token_urlsafe(32)}"
    return key, prefix, hash_key(key)


def key_prefix(credential: str) -> str | None:
    """The prefix of a well-formed key, or ``None`` if ``credential`` is not one."""
    if _KEY_PATTERN.fullmatch(credential) is None:
        return None
    return credential[:_PREFIX_LENGTH]


def key_matches(credential: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_key(credential), stored_hash)
