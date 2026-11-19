"""The scheduler process: calls the API's internal job routes on their own intervals.

Two jobs: partition maintenance (every six hours by default) and the alarm sweep (every
minute). Both run at start; then one loop tracks each job's next due time and sleeps until
the earliest. When both are due at once, maintenance runs first.

It holds no database access of its own; it authenticates to the API as caller ``scheduler``.
A failed call is logged and the loop carries on, so one bad run never stops the next, and a
failing job never stops the other.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from sentrel.settings import Settings

logger = logging.getLogger("sentrel.scheduler")

DEFAULT_MAINTENANCE_INTERVAL_S = 21600.0  # six hours
DEFAULT_SWEEP_INTERVAL_S = 60.0
REQUEST_TIMEOUT_S = 60.0
MAINTENANCE_PATH = "/internal/maintenance/partitions"
SWEEP_PATH = "/internal/alarms/sweep"


@dataclass
class _Job:
    name: str
    path: str
    interval_s: float
    due: float = 0.0


async def _call(client: httpx.AsyncClient, settings: Settings, job: _Job) -> bool:
    try:
        response = await client.post(
            settings.api_url.rstrip("/") + job.path,
            headers={"Authorization": f"Bearer {settings.scheduler_secret}"},
        )
        response.raise_for_status()
        logger.info("%s: %s", job.name, response.json())
    except Exception:  # any failure is logged; the loop and the other job carry on
        logger.error("%s failed", job.name, exc_info=True)
        return False
    return True


async def run(
    settings: Settings,
    *,
    once: bool = False,
    maintenance_interval_s: float = DEFAULT_MAINTENANCE_INTERVAL_S,
    sweep_interval_s: float = DEFAULT_SWEEP_INTERVAL_S,
    client: httpx.AsyncClient | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Run both jobs now, then each on its own interval (once: each just once).

    With ``once``, returns whether both calls succeeded; otherwise it runs until cancelled.
    ``client``, ``sleep`` and ``clock`` are injectable for tests.
    """
    owned = client is None
    http = client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S)
    start = clock()
    jobs = [
        _Job("partition maintenance", MAINTENANCE_PATH, maintenance_interval_s, start),
        _Job("alarm sweep", SWEEP_PATH, sweep_interval_s, start),
    ]
    try:
        if once:
            results = [await _call(http, settings, job) for job in jobs]
            return all(results)
        while True:
            for job in jobs:
                if job.due <= clock():
                    await _call(http, settings, job)
                    job.due += job.interval_s
                    now = clock()
                    if job.due <= now:  # it overran its interval: skip the missed runs
                        job.due = now + job.interval_s
            delay = min(job.due for job in jobs) - clock()
            if delay > 0:
                await sleep(delay)
    finally:
        if owned:
            await http.aclose()
