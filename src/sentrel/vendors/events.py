"""The scheduled vendor event pull: door and other events a vendor cloud reports.

Separate from the telemetry pull (``pull.py``) and independent of it: no lease, and none of the
gateway's pull markers (``pull_lease_until``, ``last_pull_attempt_at``, ``last_pulled_at``,
``consecutive_pull_failures``, ``last_pull_error``) or the integration's ``last_run_at`` and
auth counters are read for timing or written. Every run re-reads the last ``WINDOW``, so
nothing is lost between runs, and nothing is stored twice: an event's id is derived from its
content (``events.ingest``), so a re-read event, or the same window read by two runs at once,
is ignored. That derived id is what makes concurrent runs safe without a lease.

Per gateway: one short transaction to resolve the integration, its secret and the live devices;
the fetch with no transaction open; then one short tenant transaction per device, ingesting
with ``source="vendor"`` and ``strict=False`` (an invalid event is dropped, not an error). A
vendor error fails the gateway, and nothing from it is ingested. An event for a vendor device
that is not a live device of the gateway is ``skipped``.

Every tenant's gateways are listed first, then worked through as one list, starting at a place
that moves on every run (``rotation``, counted in the scheduler's 5-minute cadence), so slow
gateways early in the list cannot shut out the same later ones every run. None is started
once ``EVENT_PULL_BUDGET_S`` has passed since the run began; each one left, in any tenant, is
counted ``unstarted`` (the next run's window covers it), and one warning gives the count.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device, Gateway
from sentrel.events.ingest import EventIn, ingest_events
from sentrel.hierarchy.models import Site, Zone
from sentrel.rotation import rotated
from sentrel.scheduler import EVENTS_CADENCE_MINUTES
from sentrel.tenancy.models import Tenant
from sentrel.vendors import credentials
from sentrel.vendors.base import REGISTRY, VendorEvent
from sentrel.vendors.http import VendorHttp
from sentrel.vendors.models import VendorIntegration

logger = logging.getLogger("sentrel.vendors.events")

WINDOW = timedelta(hours=6)
# Under the scheduler's 300 s request timeout, which also covers a gateway started near the
# end of the budget.
EVENT_PULL_BUDGET_S = 120.0


@dataclass
class EventPullCounts:
    """``failed`` and ``unstarted`` (left by the budget) count gateways; ``skipped`` counts
    events for unknown vendor devices."""

    tenants: int = 0
    integrations: int = 0
    gateways: int = 0
    inserted: int = 0
    ignored: int = 0
    dropped: int = 0
    skipped: int = 0
    failed: int = 0
    unstarted: int = 0


@dataclass(frozen=True)
class _Target:
    vendor: str
    base_url: str
    secret: str | None
    devices: dict[str, UUID]  # external id -> device id


async def _targets(tenant_id: UUID) -> tuple[int, dict[UUID, _Target]]:
    """The tenant's enabled ``ok`` integrations whose adapter provides events, and their live
    vendor-cloud gateways with the gateway's live devices."""
    slugs = [slug for slug, adapter in REGISTRY.items() if adapter.capabilities().events]
    async with tenant_session(tenant_id) as db:
        integrations = (
            await db.execute(
                select(
                    VendorIntegration.id,
                    VendorIntegration.vendor,
                    VendorIntegration.base_url,
                    VendorIntegration.credential_ref,
                ).where(
                    VendorIntegration.deleted_at.is_(None),
                    VendorIntegration.enabled.is_(True),
                    VendorIntegration.status == "ok",
                    VendorIntegration.vendor.in_(slugs),
                )
            )
        ).all()
        by_id = {i.id: i for i in integrations}
        targets: dict[UUID, _Target] = {}
        if not by_id:
            return 0, targets
        gateways = (
            await db.execute(
                select(Gateway.id, Gateway.integration_id)
                .where(
                    Gateway.integration_id.in_(by_id),
                    Gateway.deleted_at.is_(None),
                    Gateway.kind == "vendor_cloud",
                )
                .order_by(Gateway.id)
            )
        ).all()
        for gateway_id, integration_id in gateways:
            found = by_id[integration_id]
            rows = await db.execute(
                select(Device.external_id, Device.id).where(
                    Device.gateway_id == gateway_id, Device.deleted_at.is_(None)
                )
            )
            ref = found.credential_ref
            targets[gateway_id] = _Target(
                vendor=found.vendor,
                base_url=found.base_url,
                secret=credentials.resolve(ref) if ref is not None else None,
                devices={external_id: device_id for external_id, device_id in rows},
            )
    return len(by_id), targets


async def _ingest_device(
    tenant_id: UUID,
    gateway_id: UUID,
    device_id: UUID,
    events: list[VendorEvent],
    now: datetime,
    counts: EventPullCounts,
) -> None:
    async with tenant_session(tenant_id) as db:
        device = await db.scalar(
            select(Device)
            .join(Zone, Zone.id == Device.zone_id)
            .join(Site, Site.id == Zone.site_id)
            .where(
                Device.id == device_id,
                Device.gateway_id == gateway_id,
                Device.deleted_at.is_(None),
                Zone.deleted_at.is_(None),
                Site.deleted_at.is_(None),
            )
        )
        if device is None:  # deleted or moved since it was resolved, or its zone or site is gone
            counts.skipped += len(events)
            return
        site_id = await db.scalar(select(Zone.site_id).where(Zone.id == device.zone_id))
        if site_id is None:
            raise RuntimeError("a live device's zone has no site")
        done = await ingest_events(
            db,
            tenant_id,
            device.id,
            site_id,
            [EventIn(e.type, e.ts, e.body) for e in events],
            source="vendor",
            now=now,
            strict=False,
        )
    counts.inserted += done.inserted
    counts.ignored += done.ignored
    counts.dropped += done.dropped


async def _pull_gateway(
    tenant_id: UUID,
    gateway_id: UUID,
    target: _Target,
    now: datetime,
    http: VendorHttp,
    counts: EventPullCounts,
) -> None:
    adapter_cls = REGISTRY.get(target.vendor)
    if adapter_cls is None or target.secret is None:
        raise LookupError("vendor or secret is not configured")
    adapter = adapter_cls(http, target.base_url, target.secret)
    fetched = await adapter.fetch_events(sorted(target.devices), now - WINDOW)
    by_device: dict[UUID, list[VendorEvent]] = {}
    for event in fetched:
        device_id = target.devices.get(event.vendor_device_id)
        if device_id is None:
            counts.skipped += 1
        else:
            by_device.setdefault(device_id, []).append(event)
    for device_id in sorted(by_device):
        await _ingest_device(tenant_id, gateway_id, device_id, by_device[device_id], now, counts)


async def pull_events_due(
    now: datetime,
    *,
    http: VendorHttp,
    budget_s: float = EVENT_PULL_BUDGET_S,
    clock: Callable[[], float] = time.monotonic,
) -> EventPullCounts:
    """Read the last ``WINDOW`` of events from every live tenant's event-capable gateways,
    starting none after ``budget_s`` seconds."""
    start = clock()
    async with system_session() as db:
        tenant_ids = (
            await db.scalars(
                select(Tenant.id).where(Tenant.deleted_at.is_(None)).order_by(Tenant.id)
            )
        ).all()
    counts = EventPullCounts()
    work: list[tuple[UUID, UUID, _Target]] = []
    for tenant_id in tenant_ids:
        counts.tenants += 1
        try:
            integrations, targets = await _targets(tenant_id)
        except Exception:
            logger.exception("vendor events: listing tenant %s's gateways failed", tenant_id)
            counts.failed += 1
            continue
        counts.integrations += integrations
        counts.gateways += len(targets)
        work.extend((tenant_id, gateway_id, target) for gateway_id, target in targets.items())
    for tenant_id, gateway_id, target in rotated(work, now, EVENTS_CADENCE_MINUTES):
        if clock() - start >= budget_s:
            counts.unstarted += 1
            continue
        # Counts of a failed gateway's events stay at zero: ingesting starts only after the
        # whole fetch succeeded. A later database error keeps what was written.
        try:
            await _pull_gateway(tenant_id, gateway_id, target, now, http, counts)
        except SQLAlchemyError:
            logger.warning("vendor events of gateway %s: storing failed", gateway_id)
            counts.failed += 1
        except Exception as exc:
            logger.warning(
                "vendor events of gateway %s failed (%s)", gateway_id, type(exc).__name__
            )
            counts.failed += 1
    if counts.unstarted:
        logger.warning(
            "vendor events: %.0f s budget spent, %d gateways unstarted until the next run",
            budget_s,
            counts.unstarted,
        )
    return counts
