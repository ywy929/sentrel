"""``POST /internal/vendors/pull`` and ``/events``: the scheduler's vendor jobs.

``pull`` pulls every live tenant's due integrations with ``pull.pull_due`` under its time
budget, every minute. ``events`` reads the vendors' events with ``events.pull_events_due``
under its own budget, every five minutes. The vendor HTTP client is built here, with the
30 s request timeout, and closed after the run.
"""

from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, Depends

from sentrel.internal.auth import require_caller
from sentrel.schemas import CamelModel
from sentrel.vendors import events, pull
from sentrel.vendors.http import VendorHttp

REQUEST_TIMEOUT_S = 30.0

router = APIRouter(
    prefix="/internal/vendors",
    include_in_schema=False,
    dependencies=[Depends(require_caller("scheduler"))],
)


class PullResult(CamelModel):
    tenants: int
    integrations: int
    gateways: int
    ok: int
    failed: int
    skipped: int
    errored: int
    written: int
    duplicates: int
    dropped: int


@router.post("/pull", response_model=PullResult)
async def pull_vendors() -> PullResult:
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client:
        counts = await pull.pull_due(datetime.now(UTC), http=VendorHttp(client))
    return PullResult(**vars(counts))


class EventPullResult(CamelModel):
    tenants: int
    integrations: int
    gateways: int
    inserted: int
    ignored: int
    dropped: int
    skipped: int
    failed: int
    unstarted: int


@router.post("/events", response_model=EventPullResult)
async def pull_vendor_events() -> EventPullResult:
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client:
        counts = await events.pull_events_due(datetime.now(UTC), http=VendorHttp(client))
    return EventPullResult(**vars(counts))
