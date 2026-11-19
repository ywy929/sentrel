"""The scheduler process: calls the API's maintenance route now and then every interval.

It holds no database access of its own; it authenticates to the API as caller ``scheduler``.
A failed call is logged and the loop carries on, so one bad run never stops the next.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from sentrel.settings import Settings

logger = logging.getLogger("sentrel.scheduler")

DEFAULT_INTERVAL_S = 21600.0  # six hours
REQUEST_TIMEOUT_S = 60.0
MAINTENANCE_PATH = "/internal/maintenance/partitions"


async def _maintain(client: httpx.AsyncClient, settings: Settings) -> bool:
    try:
        response = await client.post(
            settings.api_url.rstrip("/") + MAINTENANCE_PATH,
            headers={"Authorization": f"Bearer {settings.scheduler_secret}"},
        )
        response.raise_for_status()
        logger.info("partition maintenance: %s", response.json())
    except (httpx.HTTPError, ValueError):
        logger.error("partition maintenance failed", exc_info=True)
        return False
    return True


async def run(
    settings: Settings,
    *,
    once: bool = False,
    interval_s: float = DEFAULT_INTERVAL_S,
    client: httpx.AsyncClient | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Run maintenance immediately, then every ``interval_s`` seconds (once: just once).

    Returns whether the last call succeeded. ``client`` and ``sleep`` are injectable for tests.
    """
    owned = client is None
    http = client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S)
    try:
        while True:
            ok = await _maintain(http, settings)
            if once:
                return ok
            await sleep(interval_s)
    finally:
        if owned:
            await http.aclose()
