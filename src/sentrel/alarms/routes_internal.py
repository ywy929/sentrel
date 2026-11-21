"""``POST /internal/alarms/sweep``: the scheduler's alarm job, every minute.

Lists the live tenants in a system session (the sweep runs for every tenant and no request
names one), then sweeps each tenant with ``silence.sweep_tenant`` in that tenant's own
sessions, one short transaction per target. A tenant whose sweep fails outright is logged
and counted as ``errored``; the others still run.
"""

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy import select

from sentrel.alarms import silence
from sentrel.db.session import system_session
from sentrel.internal.auth import require_caller
from sentrel.schemas import CamelModel
from sentrel.tenancy.models import Tenant

logger = logging.getLogger("sentrel.alarms.sweep")

router = APIRouter(
    prefix="/internal/alarms",
    include_in_schema=False,
    dependencies=[Depends(require_caller("scheduler"))],
)


class SweepResult(CamelModel):
    tenants: int
    gateways_silent: int
    feeds_down: int
    raised: int
    touched: int
    cleared: int
    suppressed: int
    ok: int
    skipped: int
    unshelved: int
    errored: int


@router.post("/sweep", response_model=SweepResult)
async def sweep() -> SweepResult:
    now = datetime.now(UTC)
    async with system_session() as db:
        tenant_ids = (
            await db.scalars(
                select(Tenant.id).where(Tenant.deleted_at.is_(None)).order_by(Tenant.id)
            )
        ).all()
    total = silence.SweepCounts()
    for tenant_id in tenant_ids:
        try:
            total.add(await silence.sweep_tenant(tenant_id, now))
        except Exception:
            logger.exception("silence sweep of tenant %s failed", tenant_id)
            total.errored += 1
    return SweepResult(tenants=len(tenant_ids), **vars(total))
