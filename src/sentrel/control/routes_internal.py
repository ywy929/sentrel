"""``POST /internal/control/tick``: the scheduler's schedule tick, every minute.

Runs ``tick.run_tick`` with the app's command senders (``app.state.senders``, built once in
the lifespan); it builds none of its own. The tick stops starting schedules after
``tick.TICK_BUDGET_S`` and reports those it left, in every tenant, as ``skipped``.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request

from sentrel.control import tick
from sentrel.internal.auth import require_caller
from sentrel.schemas import CamelModel

router = APIRouter(
    prefix="/internal/control",
    include_in_schema=False,
    dependencies=[Depends(require_caller("scheduler"))],
)


class TickResult(CamelModel):
    tenants: int
    schedules: int
    fired: int
    locked: int
    commands: int
    dispatched: int
    rejected: int
    abandoned: int
    skipped: int


@router.post("/tick", response_model=TickResult)
async def control_tick(request: Request) -> TickResult:
    counts = await tick.run_tick(datetime.now(UTC), senders=request.app.state.senders)
    return TickResult(**vars(counts))
