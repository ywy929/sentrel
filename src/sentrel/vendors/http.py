"""HTTP helper for adapters: maps failures to vendor error classes, retries transient ones.

Error messages are fixed text plus at most a status code. They never carry the URL, the
headers (which hold secrets) or the response body, and the original exception is not chained.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from sentrel.vendors.base import VendorAuthError, VendorPermanentError, VendorTransientError

BASE_WAIT_S = 1.0


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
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
    ) -> None:
        self._client = client
        self._sleep = sleep
        self._max_retries = max_retries
        self._retry_cap_s = retry_cap_s

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> Any:
        attempt = 0
        while True:
            try:
                return await self._once(method, url, headers, params)
            except VendorTransientError as exc:
                if attempt >= self._max_retries:
                    raise
                if exc.retry_after is not None:
                    wait = min(exc.retry_after, self._retry_cap_s)
                else:
                    wait = BASE_WAIT_S * 2**attempt
                attempt += 1
                await self._sleep(wait)

    async def _once(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None,
        params: Mapping[str, str] | None,
    ) -> Any:
        try:
            response = await self._client.request(method, url, headers=headers, params=params)
        except httpx.TimeoutException:
            raise VendorTransientError(None, "vendor request timed out") from None
        except httpx.InvalidURL:
            raise VendorPermanentError("vendor request could not be built") from None
        except httpx.HTTPError:
            raise VendorTransientError(None, "vendor request failed") from None
        status = response.status_code
        if status in (401, 403):
            raise VendorAuthError(f"vendor rejected the credential (HTTP {status})") from None
        if status == 429:
            raise VendorTransientError(
                _retry_after(response), "vendor rate limit reached (HTTP 429)"
            ) from None
        if status >= 500:
            raise VendorTransientError(None, f"vendor server error (HTTP {status})") from None
        if status >= 400:
            raise VendorPermanentError(f"vendor refused the request (HTTP {status})") from None
        if status >= 300:
            raise VendorPermanentError(
                f"vendor sent an unexpected response (HTTP {status})"
            ) from None
        try:
            return response.json()
        except ValueError:
            raise VendorPermanentError("vendor response was not valid JSON") from None
