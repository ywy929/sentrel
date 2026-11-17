from functools import cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from sentrel.errors import BadRequest

MIN_PASSWORD_LENGTH = 10

_hasher = PasswordHasher()  # argon2id


MAX_EMAIL_LENGTH = 254


def normalize_email(raw: str) -> str:
    return raw.strip().lower()


def is_valid_email(normalized: str) -> bool:
    """One ``@`` with something on each side, at most 254 characters. Not a full RFC check."""
    local, at, domain = normalized.partition("@")
    return (
        bool(at and local and domain) and "@" not in domain and len(normalized) <= MAX_EMAIL_LENGTH
    )


def validate_new_password(plain: str) -> None:
    if len(plain) < MIN_PASSWORD_LENGTH:
        raise BadRequest(
            "weak_password", f"Password must be at least {MIN_PASSWORD_LENGTH} characters"
        )


def hash_password(plain: str) -> str:
    return _hasher.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, plain)
    except (VerificationError, InvalidHashError):
        return False


@cache
def dummy_hash() -> str:
    """One hash, computed on first use, for spending verify time on unknown emails."""
    return hash_password("sentrel-dummy-password")
