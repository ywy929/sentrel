import secrets
import uuid
from datetime import UTC, datetime

ALLOWED_TYPES = {"image/jpeg": "jpg", "image/png": "png"}

# Lowercase and in ASCII order, so ids sort the same as their time.
_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
_ID_CHARS = 26


def _new_id(now: datetime) -> str:
    """48-bit millisecond time then 80 random bits, as 26 sortable base32 characters."""
    millis = int(now.timestamp() * 1000)
    value = (millis << 80) | secrets.randbits(80)
    return "".join(_ALPHABET[(value >> (5 * i)) & 31] for i in reversed(range(_ID_CHARS)))


def tenant_prefix(tenant_id: uuid.UUID) -> str:
    return f"t/{tenant_id}/"


def device_prefix(tenant_id: uuid.UUID, device_id: uuid.UUID) -> str:
    return f"{tenant_prefix(tenant_id)}d/{device_id}/"


def mint_key(tenant_id: uuid.UUID, device_id: uuid.UUID, content_type: str, now: datetime) -> str:
    """A fresh server-minted key. Raises ``ValueError`` for a content type not allowed."""
    ext = ALLOWED_TYPES.get(content_type)
    if ext is None:
        raise ValueError(f"content type not allowed: {content_type!r}")
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    utc = now.astimezone(UTC)
    day = f"{utc:%Y/%m/%d}"
    return f"{device_prefix(tenant_id, device_id)}{day}/{_new_id(utc)}.{ext}"


def is_safe_key(key: str) -> bool:
    """No leading slash, backslash, empty or dot segments: the key cannot leave its root."""
    if not key or key.startswith("/") or "\\" in key:
        return False
    return all(part not in ("", ".", "..") for part in key.split("/"))


def key_in_tenant(key: str, tenant_id: uuid.UUID) -> bool:
    return is_safe_key(key) and key.startswith(tenant_prefix(tenant_id))
