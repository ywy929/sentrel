"""The server's clock, one place for every read that reports the time it answered at."""

from datetime import UTC, datetime


def server_now() -> datetime:
    return datetime.now(UTC)
