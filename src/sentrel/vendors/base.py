"""Adapter framework: normalised snapshots, capabilities, error classes, the slug registry.

No vendor shape crosses this boundary: an adapter turns whatever its vendor sends into
``Snapshot`` rows keyed by sentrel channel dot-keys. Nothing here touches the database.
"""

import math
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sentrel.vendors.http import VendorHttp


class VendorTransientError(Exception):
    """A failure worth retrying: timeout, network error, 429, 5xx."""

    def __init__(
        self, retry_after: float | None = None, message: str = "vendor temporarily unavailable"
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class VendorPermanentError(Exception):
    """A failure retrying will not fix: other 4xx, a body that is not JSON.

    ``status`` is the HTTP status when the vendor answered with one, else ``None``."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class VendorAuthError(VendorPermanentError):
    """The vendor refused the credential (401 or 403)."""


@dataclass(frozen=True)
class Snapshot:
    vendor_device_id: str
    ts: datetime
    readings: dict[str, object]


@dataclass(frozen=True)
class VendorEvent:
    vendor_device_id: str
    type: str
    ts: datetime
    body: dict[str, Any]


@dataclass(frozen=True)
class Capabilities:
    filters_by_time: bool = False
    pull_margin_seconds: int = 1800
    page_size: int | None = None
    commands: bool = False
    events: bool = False


class VendorAdapter(ABC):
    slug: str
    display_name: str
    channel_keys: tuple[str, ...]

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities()

    def __init__(self, http: "VendorHttp", base_url: str, secret: str) -> None:
        self.http = http
        self.base_url = base_url
        self.secret = secret

    @abstractmethod
    async def fetch(self, vendor_device_ids: Sequence[str], since: datetime) -> list[Snapshot]: ...

    async def send_command(
        self, vendor_device_id: str, name: str, params: Mapping[str, object]
    ) -> str | None:
        """Send one command; the vendor's reference for it, if it gave one.

        Only adapters whose ``capabilities().commands`` is true override this.
        """
        raise VendorPermanentError("vendor does not accept commands")

    async def fetch_events(
        self, vendor_device_ids: Sequence[str], since: datetime
    ) -> list[VendorEvent]:
        """The vendor's events for these devices since ``since``, as sentrel event types.

        Only adapters whose ``capabilities().events`` is true override this.
        """
        raise VendorPermanentError("vendor does not provide events")


_REGISTRY: dict[str, type[VendorAdapter]] = {}
# Read-only view: adapters are added with ``register`` only.
REGISTRY: Mapping[str, type[VendorAdapter]] = MappingProxyType(_REGISTRY)


def register(
    cls: type[VendorAdapter], *, registry: dict[str, type[VendorAdapter]] | None = None
) -> type[VendorAdapter]:
    target = _REGISTRY if registry is None else registry
    slug = getattr(cls, "slug", None)
    if not isinstance(slug, str) or not slug:
        raise ValueError("adapter has no slug")
    name = getattr(cls, "display_name", None)
    if not isinstance(name, str) or not name:
        raise ValueError(f"adapter {slug!r} has no display name")
    if slug in target:
        raise ValueError(f"adapter slug {slug!r} is already registered")
    target[slug] = cls
    return cls


def adapter_for(slug: str) -> type[VendorAdapter]:
    return REGISTRY[slug]


def filter_snapshots(
    rows: Iterable[Snapshot], wanted: set[str], since: datetime, *, filters_by_time: bool
) -> list[Snapshot]:
    """Drop rows for unknown device ids, and rows older than ``since`` when the vendor
    could not filter by time itself."""
    return [r for r in rows if r.vendor_device_id in wanted and (filters_by_time or r.ts >= since)]


def parse_ts(value: object) -> datetime | None:
    """Aware ISO 8601 string or epoch seconds to an aware UTC datetime; else ``None``."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            if not math.isfinite(value):
                return None
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.strip())
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return None
