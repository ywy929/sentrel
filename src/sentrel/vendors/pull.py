"""The scheduled vendor pull: one gateway at a time, never calling a vendor inside a transaction.

``pull_gateway`` runs four steps, each in its own short transaction except the fetch:

1. **Claim.** Load the live ``vendor_cloud`` gateway and its live integration. A disabled or
   ``auth_failed`` integration is ``skipped``. Take the lease (``pull_lease_until``) only if
   it is free or has run out, else ``skipped``; set ``last_pull_attempt_at`` and read the live
   devices' external ids and the window start. A ``skipped`` pull touches no marker. A
   missing secret or an unknown vendor is a ``config`` failure, recorded like any other.
2. **Fetch**, with no transaction open: the adapter's ``fetch``.
3. **Write.** Ensure the months first, then one tenant transaction per device in id order:
   re-load the device, ingest its samples, evaluate its thresholds when anything was stored.
   A database error stops the writes (devices already written stay written; the window does
   not move, so the next pull writes the rest and counts the rest as duplicates).
4. **Record.** Success moves ``last_pulled_at`` to the pull's start and clears the failure
   markers; a failure counts and records a fixed message for its class. The lease is released
   only while it is still this pull's (a pull that overran its lease must not free another
   pull's). When the pull is cancelled or the record itself fails, the lease is released on
   its own, best effort.

**Lock order.** The claim and the record lock only the gateway row (their ``UPDATE``) and
then, in the record, the integration row; neither takes an alarm lock. The per-device writes
are the REST ingest's transaction: the type row ``FOR SHARE`` and the telemetry rows, then
``evaluate_device`` takes the device's alarm lock and nothing stronger than ``FOR KEY SHARE``
after it, as ``alarms/store.py`` requires.

**Auth failures.** The integration's count is moved with one atomic ``UPDATE`` that also
derives ``status`` from the incremented value, so a PATCH that resets both concurrently is
never overwritten by a stale value read here.
"""

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from sentrel.alarms.thresholds import evaluate_device
from sentrel.db.session import system_session, tenant_session
from sentrel.devices.models import Device, Gateway
from sentrel.errors import ServiceUnavailable
from sentrel.telemetry.ingest import Sample, ingest_samples
from sentrel.telemetry.partitions import ensure_months, month_of
from sentrel.tenancy.models import Tenant
from sentrel.vendors import credentials
from sentrel.vendors.base import (
    REGISTRY,
    Snapshot,
    VendorAuthError,
    VendorPermanentError,
    VendorTransientError,
)
from sentrel.vendors.http import VendorHttp
from sentrel.vendors.models import VendorIntegration

logger = logging.getLogger("sentrel.vendors.pull")

LEASE = timedelta(minutes=5)
FIRST_WINDOW = timedelta(hours=1)
AUTH_FAILURES_TO_STOP = 3
DEFAULT_BUDGET_S = 120.0
# An integration a few seconds short of its interval is due: the scheduler's tick runs the
# sweep first, so it reaches the pull a little late, and the next tick a little early.
DUE_TOLERANCE = timedelta(seconds=5)

ErrorClass = Literal["auth", "transient", "permanent", "config", "database", "unexpected"]

# Fixed text only: never a URL, host, credential or exception text.
MESSAGES: dict[ErrorClass, str] = {
    "auth": "The vendor rejected the integration's credential",
    "transient": "The vendor was unavailable; the pull will be retried",
    "permanent": "The vendor refused the request or sent an unusable response",
    "config": "The integration's credential or vendor is not configured on the server",
    "database": "The pulled readings could not be stored",
    "unexpected": "The pull failed unexpectedly",
}


@dataclass(frozen=True)
class PullOutcome:
    status: Literal["ok", "failed", "skipped"]
    written: int = 0
    duplicates: int = 0
    dropped: int = 0
    devices: int = 0
    error_class: ErrorClass | None = None


SKIPPED = PullOutcome("skipped")


@dataclass(frozen=True)
class _Claim:
    integration_id: UUID
    vendor: str
    base_url: str
    secret: str | None
    devices: dict[str, UUID]  # external id -> device id
    since: datetime
    lease_until: datetime


class _Failed(Exception):
    def __init__(self, error_class: ErrorClass) -> None:
        super().__init__(error_class)
        self.error_class = error_class


@dataclass
class _Written:
    written: int = 0
    duplicates: int = 0
    dropped: int = 0
    devices: int = 0


# ---- step 1: claim ---------------------------------------------------------------------


async def _claim(tenant_id: UUID, gateway_id: UUID, now: datetime) -> _Claim | None:
    async with tenant_session(tenant_id) as db:
        found = (
            await db.execute(
                select(
                    VendorIntegration.id,
                    VendorIntegration.vendor,
                    VendorIntegration.base_url,
                    VendorIntegration.credential_ref,
                    VendorIntegration.enabled,
                    VendorIntegration.status,
                )
                .join(Gateway, Gateway.integration_id == VendorIntegration.id)
                .where(
                    Gateway.id == gateway_id,
                    Gateway.deleted_at.is_(None),
                    Gateway.kind == "vendor_cloud",
                    VendorIntegration.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        if found is None or not found.enabled or found.status != "ok":
            return None
        last_pulled = await db.execute(
            update(Gateway)
            .where(
                Gateway.id == gateway_id,
                Gateway.deleted_at.is_(None),
                (Gateway.pull_lease_until.is_(None)) | (Gateway.pull_lease_until <= now),
            )
            .values(pull_lease_until=now + LEASE, last_pull_attempt_at=now)
            .returning(Gateway.last_pulled_at)
        )
        claimed = last_pulled.one_or_none()
        if claimed is None:
            return None  # another pull holds the lease
        rows = await db.execute(
            select(Device.external_id, Device.id).where(
                Device.gateway_id == gateway_id, Device.deleted_at.is_(None)
            )
        )
        devices = {external_id: device_id for external_id, device_id in rows}
    adapter = REGISTRY.get(found.vendor)  # an unknown vendor fails as `config` before any fetch
    if claimed.last_pulled_at is None:
        since = now - FIRST_WINDOW
    else:
        margin = adapter.capabilities().pull_margin_seconds if adapter is not None else 0
        since = claimed.last_pulled_at - timedelta(seconds=margin)
    ref = found.credential_ref
    return _Claim(
        integration_id=found.id,
        vendor=found.vendor,
        base_url=found.base_url,
        secret=credentials.resolve(ref) if ref is not None else None,
        devices=devices,
        since=since,
        lease_until=now + LEASE,
    )


# ---- step 3: write ---------------------------------------------------------------------


async def _write_device(
    tenant_id: UUID, gateway_id: UUID, device_id: UUID, rows: list[Snapshot], now: datetime
) -> _Written:
    async with tenant_session(tenant_id) as db:
        device = await db.scalar(
            select(Device).where(
                Device.id == device_id,
                Device.gateway_id == gateway_id,
                Device.deleted_at.is_(None),
            )
        )
        if device is None:
            return _Written()  # deleted or moved since the claim
        result = await ingest_samples(
            db, device=device, samples=[Sample(ts=r.ts, readings=r.readings) for r in rows], now=now
        )
        if result.accepted > 0:
            await evaluate_device(db, device=device, now=now)
    return _Written(result.accepted, result.duplicates, len(result.dropped), 1)


async def _write(
    tenant_id: UUID,
    gateway_id: UUID,
    claim: _Claim,
    snapshots: list[Snapshot],
    now: datetime,
    total: _Written,
) -> None:
    """Write the snapshots device by device, adding each device's counts to ``total`` as it
    commits, so a failure part-way still reports what was written."""
    by_device: dict[UUID, list[Snapshot]] = defaultdict(list)
    for snap in snapshots:
        device_id = claim.devices.get(snap.vendor_device_id)
        if device_id is not None:  # an unknown vendor device is ignored
            by_device[device_id].append(snap)
    try:
        await ensure_months({month_of(s.ts.astimezone(UTC).date()) for s in snapshots})
        for device_id in sorted(by_device):
            done = await _write_device(tenant_id, gateway_id, device_id, by_device[device_id], now)
            total.written += done.written
            total.duplicates += done.duplicates
            total.dropped += done.dropped
            total.devices += done.devices
    except (SQLAlchemyError, ServiceUnavailable):
        logger.warning("vendor pull of gateway %s: storing failed", gateway_id, exc_info=True)
        raise _Failed("database") from None


# ---- step 4: record --------------------------------------------------------------------


def _released(lease_until: datetime) -> Any:
    """The lease column with this pull's lease cleared, and any other pull's kept."""
    return case((Gateway.pull_lease_until == lease_until, None), else_=Gateway.pull_lease_until)


async def _record_ok(tenant_id: UUID, gateway_id: UUID, claim: _Claim, now: datetime) -> None:
    async with tenant_session(tenant_id) as db:
        await db.execute(
            update(Gateway)
            .where(Gateway.id == gateway_id)
            .values(
                last_pulled_at=now,
                consecutive_pull_failures=0,
                last_pull_error=None,
                pull_lease_until=_released(claim.lease_until),
            )
        )
        await db.execute(
            update(VendorIntegration)
            .where(VendorIntegration.id == claim.integration_id)
            .values(consecutive_auth_failures=0)
        )


async def _record_failure(
    tenant_id: UUID, gateway_id: UUID, claim: _Claim, error_class: ErrorClass, now: datetime
) -> None:
    error = {"class": error_class, "message": MESSAGES[error_class], "at": now.isoformat()}
    async with tenant_session(tenant_id) as db:
        await db.execute(
            update(Gateway)
            .where(Gateway.id == gateway_id)
            .values(
                consecutive_pull_failures=Gateway.consecutive_pull_failures + 1,
                last_pull_error=error,
                pull_lease_until=_released(claim.lease_until),
            )
        )
        if error_class == "auth":
            # One statement: SET expressions read the row as it is when locked, so a
            # concurrent PATCH's reset is either fully before or fully after this.
            count = VendorIntegration.consecutive_auth_failures + 1
            await db.execute(
                update(VendorIntegration)
                .where(VendorIntegration.id == claim.integration_id)
                .values(
                    consecutive_auth_failures=count,
                    status=case(
                        (count >= AUTH_FAILURES_TO_STOP, "auth_failed"),
                        else_=VendorIntegration.status,
                    ),
                )
            )


async def _release_lease(tenant_id: UUID, gateway_id: UUID, claim: _Claim) -> None:
    """Free this pull's lease after a cancellation or a failed record; never raises."""
    try:
        async with tenant_session(tenant_id) as db:
            await db.execute(
                update(Gateway)
                .where(Gateway.id == gateway_id)
                .values(pull_lease_until=_released(claim.lease_until))
            )
    except Exception:
        logger.warning("vendor pull of gateway %s: releasing the lease failed", gateway_id)


# ---- one gateway -----------------------------------------------------------------------


async def _fetch_and_write(
    tenant_id: UUID,
    gateway_id: UUID,
    claim: _Claim,
    now: datetime,
    http: VendorHttp,
    done: _Written,
) -> None:
    adapter_cls = REGISTRY.get(claim.vendor)
    if adapter_cls is None or claim.secret is None:
        raise _Failed("config")
    adapter = adapter_cls(http, claim.base_url, claim.secret)
    try:
        snapshots = await adapter.fetch(sorted(claim.devices), claim.since)
    except VendorAuthError:
        raise _Failed("auth") from None
    except VendorPermanentError:
        raise _Failed("permanent") from None
    except VendorTransientError:
        raise _Failed("transient") from None
    await _write(tenant_id, gateway_id, claim, snapshots, now, done)


async def pull_gateway(
    tenant_id: UUID, gateway_id: UUID, *, now: datetime, http: VendorHttp
) -> PullOutcome:
    """Pull one ``vendor_cloud`` gateway's readings since its window start (see module doc)."""
    claim = await _claim(tenant_id, gateway_id, now)
    if claim is None:
        return SKIPPED
    done = _Written()
    error_class: ErrorClass | None = None
    recorded = False
    try:
        try:
            await _fetch_and_write(tenant_id, gateway_id, claim, now, http, done)
        except _Failed as failed:
            error_class = failed.error_class
        except Exception:
            logger.exception("vendor pull of gateway %s failed unexpectedly", gateway_id)
            error_class = "unexpected"
        if error_class is None:
            await _record_ok(tenant_id, gateway_id, claim, now)
        else:
            logger.warning("vendor pull of gateway %s failed: %s", gateway_id, error_class)
            await _record_failure(tenant_id, gateway_id, claim, error_class, now)
        recorded = True
    finally:
        if not recorded:  # cancelled, or the record itself failed
            await _release_lease(tenant_id, gateway_id, claim)
    return PullOutcome(
        "ok" if error_class is None else "failed",
        done.written,
        done.duplicates,
        done.dropped,
        done.devices,
        error_class,
    )


# ---- every due integration -------------------------------------------------------------


@dataclass
class PullRunCounts:
    """``gateways`` counts the gateways of due integrations; each is then ``ok``, ``failed``,
    ``skipped`` (including those the budget left unstarted) or ``errored`` (the claim or the
    record itself failed)."""

    tenants: int = 0
    integrations: int = 0
    gateways: int = 0
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    errored: int = 0
    written: int = 0
    duplicates: int = 0
    dropped: int = 0


async def _due_gateways(tenant_id: UUID, now: datetime) -> tuple[int, list[UUID]]:
    """Mark the tenant's due integrations (last run + interval <= now + ``DUE_TOLERANCE``) as
    run now; their live gateways, least recently attempted first (never attempted before any),
    then by id. A run the budget cut short thus starts next time with the gateways it left."""
    async with tenant_session(tenant_id) as db:
        interval = func.make_interval(0, 0, 0, 0, 0, 0, VendorIntegration.pull_interval_seconds)
        due = (
            await db.scalars(
                update(VendorIntegration)
                .where(
                    VendorIntegration.deleted_at.is_(None),
                    VendorIntegration.enabled.is_(True),
                    VendorIntegration.status == "ok",
                    VendorIntegration.last_run_at.is_(None)
                    | (VendorIntegration.last_run_at + interval <= now + DUE_TOLERANCE),
                )
                .values(last_run_at=now)
                .returning(VendorIntegration.id)
            )
        ).all()
        if not due:
            return 0, []
        gateways = (
            await db.execute(
                select(Gateway.id)
                .where(
                    Gateway.integration_id.in_(due),
                    Gateway.deleted_at.is_(None),
                    Gateway.kind == "vendor_cloud",
                )
                .order_by(Gateway.last_pull_attempt_at.asc().nulls_first(), Gateway.id)
            )
        ).scalars()
        return len(due), list(gateways)


async def pull_due(
    now: datetime,
    *,
    http: VendorHttp,
    budget_s: float = DEFAULT_BUDGET_S,
    clock: Callable[[], float] = time.monotonic,
) -> PullRunCounts:
    """Pull every live tenant's due integrations, until ``budget_s`` seconds have passed.

    ``now`` is the run's start; each gateway is pulled at ``now`` plus the time the run has
    taken so far, so a late gateway's lease and markers are not stamped in the past.

    A gateway of a due integration not started within the budget counts as ``skipped`` (its
    integration waits for its next interval). Tenants not reached before the budget ran out
    are left untouched, so their integrations are still due on the next run.
    """
    start = clock()
    async with system_session() as db:
        tenant_ids = (
            await db.scalars(
                select(Tenant.id).where(Tenant.deleted_at.is_(None)).order_by(Tenant.id)
            )
        ).all()
    counts = PullRunCounts()
    for tenant_id in tenant_ids:
        if clock() - start >= budget_s:
            break
        counts.tenants += 1
        try:
            integrations, gateways = await _due_gateways(tenant_id, now)
        except Exception:
            logger.exception("vendor pull: listing tenant %s's integrations failed", tenant_id)
            counts.errored += 1
            continue
        counts.integrations += integrations
        counts.gateways += len(gateways)
        for gateway_id in gateways:
            if clock() - start >= budget_s:
                counts.skipped += 1
                continue
            at = now + timedelta(seconds=clock() - start)
            try:
                outcome = await pull_gateway(tenant_id, gateway_id, now=at, http=http)
            except Exception:
                logger.exception("vendor pull of gateway %s failed", gateway_id)
                counts.errored += 1
                continue
            if outcome.status == "ok":
                counts.ok += 1
            elif outcome.status == "failed":
                counts.failed += 1
            else:
                counts.skipped += 1
            counts.written += outcome.written
            counts.duplicates += outcome.duplicates
            counts.dropped += outcome.dropped
    return counts
