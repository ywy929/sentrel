"""HTTP helper for adapters: maps failures to vendor error classes, retries transient ones.

Error messages are fixed text plus at most a status code. They never carry the URL, the
headers (which hold secrets) or the response body. Every error is raised outside the
``except`` that caught the httpx exception, so neither ``__cause__`` nor ``__context__``
refers to it.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from sentrel.vendors.base import VendorAuthError, VendorPermanentError, VendorTransientError

BASE_WAIT_S = 1.0


def _retry_after(response: httpx.Response, now: datetime) -> float | None:
    """``Retry-After`` as seconds from ``now``: delta-seconds or an HTTP-date; else ``None``."""
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        try:
            when = parsedate_to_datetime(raw.strip())
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            return None
        seconds = (when - now).total_seconds()
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


class VendorHttp:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_retries: int = 2,
        retry_cap_s: float = 10.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._sleep = sleep
        self._max_retries = max_retries
        self._retry_cap_s = retry_cap_s
        self._clock = clock

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json: Any = None,
    ) -> Any:
        attempt = 0
        while True:
            try:
                return await self._once(method, url, headers, params, json)
            except VendorTransientError as exc:
                if attempt >= self._max_retries:
                    raise
                if exc.retry_after is not None:
                    wait = min(exc.retry_after, self._retry_cap_s)
                else:
                    wait = BASE_WAIT_S * 2**attempt
                attempt += 1
                await self._sleep(wait)

    async def _send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None,
        params: Mapping[str, str] | None,
        json: Any,
    ) -> httpx.Response | Exception:
        """The response, or the vendor error to raise (returned, so it has no context)."""
        try:
            return await self._client.request(
                method, url, headers=headers, params=params, json=json
            )
        except httpx.TimeoutException:
            return VendorTransientError(None, "vendor request timed out")
        except (httpx.InvalidURL, httpx.UnsupportedProtocol):
            return VendorPermanentError("vendor request could not be built")
        except httpx.DecodingError:
            return VendorPermanentError("vendor response could not be decoded")
        except httpx.HTTPError:
            return VendorTransientError(None, "vendor request failed")

    async def _once(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None,
        params: Mapping[str, str] | None,
        json: Any,
    ) -> Any:
        sent = await self._send(method, url, headers, params, json)
        if isinstance(sent, Exception):
            raise sent
        response = sent
        status = response.status_code
        if status in (401, 403):
            raise VendorAuthError(f"vendor rejected the credential (HTTP {status})", status)
        if status == 429:
            raise VendorTransientError(
                _retry_after(response, self._clock()), "vendor rate limit reached (HTTP 429)"
            )
        if status >= 500:
            raise VendorTransientError(None, f"vendor server error (HTTP {status})")
        if status >= 400:
            raise VendorPermanentError(f"vendor refused the request (HTTP {status})", status)
        if status >= 300:
            raise VendorPermanentError(
                f"vendor sent an unexpected response (HTTP {status})", status
            )
        parsed = _json(response)
        if parsed is _NOT_JSON:
            raise VendorPermanentError("vendor response was not valid JSON")
        return parsed


_NOT_JSON = object()


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return _NOT_JSON
